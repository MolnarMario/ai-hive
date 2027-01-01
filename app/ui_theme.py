"""Theming: a registry of selectable skins + the single application stylesheet.

Skins work like old Winamp skins — the user picks one from a dropdown and the
whole chrome re-colors live. Every color in the app (QSS chrome AND the Python-
side console text formats) reads from the module-level `Palette`; `apply_theme`
rewrites Palette's attributes (and `ANSI_16`, the font globals) IN PLACE, so all
existing `Palette.X` / `ANSI_16` references across the app pick up the new theme
with no per-call-site changes. Callers then rebuild the QSS and repolish.

Adding a skin = adding one `Theme(...)` to `THEMES`. Nothing else.
"""

import os
import tempfile
from dataclasses import dataclass, field


@dataclass(frozen=True)
class Theme:
    id: str
    name: str            # shown in the dropdown
    # --- surfaces ---
    bg_root: str         # app background / grid ground
    bg_panel: str        # sidebar / top bar / activity chrome
    bg_card: str         # terminal card body frame
    bg_console: str      # console/terminal viewport
    bg_input: str
    bg_hover: str
    bg_active: str       # active sidebar row
    border: str
    border_soft: str
    # --- accents ---
    accent_gold: str     # primary chrome accent
    accent_gold_dim: str
    accent_focus: str    # focused-card border (orange in dark, ultramarine in ms)
    selection: str
    green: str
    red: str
    yellow: str
    # --- text ---
    text: str            # primary chrome text
    text_dim: str
    text_faint: str
    console_fg: str
    input_echo: str
    system_msg: str
    selection_fg: str    # text color ON a selection highlight (contrast-safe)
    # --- card running-head (title bar) ---
    bg_cardhead: str
    cardhead_fg: str
    cardhead_sub: str
    appname_fg: str      # top-bar wordmark color
    scroll_hover: str    # scrollbar handle hover
    # --- fonts ---
    display_font: str    # titles / wordmark (serif inscriptional in manuscript)
    body_font: str       # chrome labels / names
    console_font: str    # terminals (always mono)
    # --- 16-colour ANSI (tuned to bg_console) ---
    ansi: tuple
    # --- flags ---
    light: bool = False    # light chrome (affects a few QSS choices)
    ornament: str = ""     # painter set: "manuscript" | "mechanicus" | ""


_CONSOLA = 'Consolas, "Cascadia Mono", monospace'

# ANSI tuned for a near-black console (the classic dark set).
_ANSI_DARK = (
    "#3b3b3b", "#f44747", "#6a9955", "#dcdcaa",
    "#569cd6", "#c586c0", "#4fc1ff", "#d4d4d4",
    "#6b6b6b", "#ff6b6b", "#8ec07c", "#f0e68c",
    "#74b0f1", "#d8a0df", "#7fd8ff", "#f2f2f2",
)
# ANSI tuned to read on a LIGHT vellum background (darker, saturated inks).
_ANSI_VELLUM = (
    "#5a4636", "#a3272b", "#3f6d34", "#8a6a12",
    "#1f4a8f", "#7a3d86", "#1d6a86", "#2b1f0f",
    "#7c6450", "#b62e2c", "#4f7d3f", "#a9822a",
    "#22539c", "#9c5ea6", "#2b7fa0", "#000000",
)

# --------------------------------------------------------------- registry ---

THEMES: dict[str, Theme] = {
    # The shipped look, unchanged — dark warm parchment + illuminated gold.
    "scriptorium-dark": Theme(
        id="scriptorium-dark", name="Scriptorium (Dark)",
        bg_root="#12100c", bg_panel="#17140e", bg_card="#1b1712",
        bg_console="#0d0d0d", bg_input="#151209", bg_hover="#24201a",
        bg_active="#2a2212", border="#2c2822", border_soft="#211d17",
        accent_gold="#c9a227", accent_gold_dim="#8a7320", accent_focus="#e8983a",
        selection="#3b82f6", green="#5fae6b", red="#d1564f", yellow="#d9b24a",
        text="#ece3d0", text_dim="#9a9080", text_faint="#6a6153",
        console_fg="#c9d1d9", input_echo="#d9b24a", system_msg="#9a9080",
        selection_fg="#ffffff",
        bg_cardhead="#17140e", cardhead_fg="#ece3d0", cardhead_sub="#9a9080",
        appname_fg="#ece3d0", scroll_hover="#3d3d3d",
        display_font='"Constantia", "Cambria", "Georgia", serif',
        body_font='"Segoe UI", sans-serif', console_font=_CONSOLA,
        ansi=_ANSI_DARK),

    # The illuminated-manuscript design: light vellum chrome, ultramarine
    # running-heads, gold rules, parchment terminals. Ornaments in Phase B.
    "illuminated-manuscript": Theme(
        id="illuminated-manuscript", name="Illuminated Manuscript",
        bg_root="#e6d7b1",       # vellum deep (page ground behind folios)
        bg_panel="#f4ead0",      # vellum light (rail / top bar / activity)
        bg_card="#f7efd6",       # folio frame
        bg_console="#fbf4df",    # parchment terminal
        bg_input="#fcf6e4",
        bg_hover="#ecdfbf",
        bg_active="#efe0b8",
        border="#c39430",        # gold border
        border_soft="#cdb583",
        accent_gold="#b98a2e", accent_gold_dim="#9c7a3a",
        accent_focus="#173571",  # focused folio → ultramarine
        selection="#c9a94e",
        green="#3f6d34", red="#8a1f22", yellow="#8a611c",
        text="#2b1f0f",          # ink
        text_dim="#6b4e22", text_faint="#9c7a3a",
        console_fg="#2b1f0f",    # ink on parchment
        input_echo="#8a1f22",    # vermillion echo
        system_msg="#7a5e34",
        selection_fg="#2b1f0f",  # dark ink on the light gold selection

        bg_cardhead="#173571",   # ultramarine running-head
        cardhead_fg="#f0d777",   # gold title
        cardhead_sub="#a9bce0",
        appname_fg="#173571",    # ultramarine wordmark
        scroll_hover="#c39430",
        display_font='"Cinzel Decorative", "Cinzel", "Constantia", "Georgia", serif',
        body_font='"Spectral", "EB Garamond", "Georgia", serif',
        console_font=_CONSOLA,
        ansi=_ANSI_VELLUM, light=True, ornament="manuscript"),

    # Warhammer 40K Adeptus Mechanicus cogitator: green-phosphor CRT on
    # brushed gunmetal, amber telemetry. Dark, so terminals read fine.
    "adeptus-mechanicus": Theme(
        id="adeptus-mechanicus", name="Adeptus Mechanicus",
        bg_root="#070a09",        # desk backdrop
        bg_panel="#0a1f17",       # rail / top bar (green glass)
        bg_card="#0a2418",        # agent cell frame
        bg_console="#05140d",     # terminal glass (near-black green)
        bg_input="#041009",
        bg_hover="#123a2b",
        bg_active="#103528",
        border="#1d5a44",         # phosphor-green border
        border_soft="#164536",
        accent_gold="#5fe8ac", accent_gold_dim="#2f9a76",  # phosphor accents
        accent_focus="#5fe8ac",   # focused cell → bright phosphor
        selection="#3a9a78",
        green="#5fe8ac", red="#e0554a", yellow="#e0a838",  # amber = yellow slot
        text="#a7ecc9",           # phosphor body
        text_dim="#4fbf94", text_faint="#2f9a76",
        console_fg="#a7ecc9",     # phosphor terminal text
        input_echo="#6effc0",     # bright green echo
        system_msg="#4fbf94",
        selection_fg="#04180f",   # near-black on the green selection
        bg_cardhead="#0e3a2b",    # running-head green
        cardhead_fg="#9dffcf",    # bright phosphor title
        cardhead_sub="#e0a838",   # amber "machine spirit" eyebrow
        appname_fg="#9dffcf",     # phosphor wordmark
        scroll_hover="#2f9a76",
        display_font='"Cinzel Decorative", "Cinzel", "Constantia", "Georgia", serif',
        body_font='"Spectral", "EB Garamond", "Georgia", serif',
        console_font='"Share Tech Mono", Consolas, monospace',
        ansi=_ANSI_DARK, ornament="mechanicus"),

    # A clean modern dark option (neutral slate + blue), standard dark ANSI.
    "obsidian": Theme(
        id="obsidian", name="Obsidian",
        bg_root="#0f1117", bg_panel="#161922", bg_card="#1a1e28",
        bg_console="#0b0d12", bg_input="#12151d", bg_hover="#232836",
        bg_active="#1e2735", border="#2a2f3c", border_soft="#20242f",
        accent_gold="#5aa0ff", accent_gold_dim="#3f6ea8", accent_focus="#5aa0ff",
        selection="#3b82f6", green="#4ec9b0", red="#f14c4c", yellow="#d7ba7d",
        text="#d6dae2", text_dim="#8b93a3", text_faint="#5c6373",
        console_fg="#d6dae2", input_echo="#5aa0ff", system_msg="#8b93a3",
        selection_fg="#ffffff",
        bg_cardhead="#161922", cardhead_fg="#d6dae2", cardhead_sub="#8b93a3",
        appname_fg="#d6dae2", scroll_hover="#3a4152",
        display_font='"Segoe UI Semibold", "Segoe UI", sans-serif',
        body_font='"Segoe UI", sans-serif', console_font=_CONSOLA,
        ansi=_ANSI_DARK),
}

DEFAULT_THEME_ID = "scriptorium-dark"


# ------------------------------------------------------ live-mutable state ---
# Populated from the active Theme by apply_theme(); read everywhere as before.

class Palette:
    """Active theme's colors. Attributes are rewritten by apply_theme() so all
    existing `Palette.X` reads across the app follow the selected skin.
    ACCENT_BLUE is a legacy alias kept pointing at the primary accent."""
    pass


ANSI_16: list = list(_ANSI_DARK)   # mutated in place (kept as the same object)
DISPLAY_FONT = THEMES[DEFAULT_THEME_ID].display_font
BODY_FONT = THEMES[DEFAULT_THEME_ID].body_font

# the card header's lane chip paints its own icon and text
# (header_icons.LaneChip) and sizes itself from these
LANE_ICON_PX = 16
LANE_ICON_GAP_PX = 4
LANE_PAD_PX = 5
CONSOLE_FONT = THEMES[DEFAULT_THEME_ID].console_font
ACTIVE_THEME: Theme = THEMES[DEFAULT_THEME_ID]

DEFAULT_CONSOLE_PX = 13
CONSOLE_FONT_PX = DEFAULT_CONSOLE_PX


def saved_theme_id(ui: dict) -> str | None:
    """The session's saved skin, or None when it names no known theme."""
    tid = ui.get("theme")
    return tid if tid in THEMES else None


def saved_console_px(ui: dict) -> int:
    """The session's saved console font size, or 0 when it is unset or
    outside 7 to 40 px."""
    px = int(ui.get("console_font_px", 0) or 0)
    return px if 7 <= px <= 40 else 0


# ------------------------------------------------------- terminal font ---
# Options > Appearance > Terminal font: id -> (dropdown label, families).
# The session stores the id, never a family, so "theme" keeps following the
# skin. The families are the names Qt reports for the bundled files in
# app/assets/fonts (QFontDatabase.applicationFontFamilies), which is why
# JetBrains Mono is "JetBrains Mono NL" (the no-ligature build: a ligature
# draws two cells as one glyph) and OpenDyslexic Mono is "OpenDyslexicMono".
#
# "default" is what AI Hive drew before the picker existed, and stays the
# default so nobody's terminals change on upgrade: Consolas in the agent
# terminals (TerminalView hardcoded it), the skin's console_font in
# line-mode cards (#Console/#CardInput read CONSOLE_FONT). The two differ
# only in Adeptus Mechanicus, whose console_font is Share Tech Mono. "theme"
# puts the skin's font in both.
TERMINAL_FONTS: dict[str, tuple[str, tuple[str, ...]]] = {
    "default": ("Default", ("Consolas",)),
    "theme": ("Theme font", ()),
    "consolas": ("Consolas", ("Consolas",)),
    "cascadia": ("Cascadia Mono", ("Cascadia Mono",)),
    "jetbrains": ("JetBrains Mono", ("JetBrains Mono NL",)),
    "plex": ("IBM Plex Mono", ("IBM Plex Mono",)),
    "atkinson": ("Atkinson Hyperlegible Mono", ("Atkinson Hyperlegible Mono",)),
    "opendyslexic": ("OpenDyslexic Mono", ("OpenDyslexicMono",)),
}
DEFAULT_TERMINAL_FONT = "default"
TERMINAL_FONT = DEFAULT_TERMINAL_FONT
# Fonts the user loaded from a file (app/custom_fonts.py), in the same shape.
# The id is CUSTOM_FONT_PREFIX plus the copy's file name in the fonts folder
# beside session.json, so a saved pick resolves only once launch has
# registered that file again, and a deleted file falls back to Default like
# any unknown id.
CUSTOM_FONT_PREFIX = "custom:"
CUSTOM_TERMINAL_FONTS: dict[str, tuple[str, tuple[str, ...]]] = {}
# extra px between letters in the agent terminals (Options > Letter spacing)
MAX_LETTER_PX = 3
TERMINAL_LETTER_PX = 0
# Where a picked family has no glyph, Qt tries the next family in the list
# before its system-wide fallback. Consolas covers box drawing and most of
# what Claude prints, and OpenDyslexic Mono and Atkinson Hyperlegible Mono
# have neither.
_FALLBACK_FAMILY = "Consolas"
_GENERIC_FAMILIES = {"monospace", "sans-serif", "serif", "cursive",
                     "fantasy", "system-ui"}


def css_families(chain: str) -> list[str]:
    """The family names in a CSS font-family chain, in order, quotes
    stripped and generic families dropped: '"Share Tech Mono", Consolas,
    monospace' gives ["Share Tech Mono", "Consolas"]."""
    out: list[str] = []
    for part in chain.split(","):
        name = part.strip().strip("\"'").strip()
        if name and name.lower() not in _GENERIC_FAMILIES and name not in out:
            out.append(name)
    return out


def terminal_fonts() -> dict[str, tuple[str, tuple[str, ...]]]:
    """Every font the picker offers: the built-in table, then the user's."""
    return {**TERMINAL_FONTS, **CUSTOM_TERMINAL_FONTS}


def terminal_font_families(font_id: str | None = None) -> list[str]:
    """The families an agent terminal hands QFont.setFamilies for `font_id`
    (the active pick when None), most wanted first."""
    fid = TERMINAL_FONT if font_id is None else font_id
    if fid == "theme":
        return css_families(CONSOLE_FONT) or [_FALLBACK_FAMILY]
    table = terminal_fonts()
    fams = list(table.get(fid, table[DEFAULT_TERMINAL_FONT])[1])
    if _FALLBACK_FAMILY not in fams:
        fams.append(_FALLBACK_FAMILY)
    return fams


def line_console_font() -> str:
    """The font-family chain of the line-mode console and its input box.
    "default" keeps the skin's console_font there, as before the picker."""
    if TERMINAL_FONT == DEFAULT_TERMINAL_FONT:
        return CONSOLE_FONT
    return ", ".join(f'"{f}"' for f in terminal_font_families()) + ", monospace"


def saved_terminal_font(ui: dict) -> str:
    """The session's terminal font id, or the default for a missing or
    unknown one."""
    fid = ui.get("terminal_font")
    return fid if isinstance(fid, str) and fid in terminal_fonts() \
        else DEFAULT_TERMINAL_FONT


def saved_letter_px(ui: dict) -> int:
    """The session's terminal letter spacing, clamped to 0..MAX_LETTER_PX.
    Anything that isn't a whole number is 0."""
    px = ui.get("terminal_letter_px", 0)
    if isinstance(px, bool) or not isinstance(px, int):
        return 0
    return max(0, min(MAX_LETTER_PX, px))


# ------------------------------------------------------------ vendor inks ---
# The live model chip (#CardModel) is coloured by WHOSE agent it is, not by the
# active skin -- so a hive of mixed agents is readable at a glance and the same
# agent keeps the same ink after a theme switch. These are FIXED constants and
# NOT `Palette` reads, for the same reason as ornaments.TASKBAR_WORKING: they
# identify a vendor rather than decorate our chrome, and a vendor's colour does
# not change when the user picks another skin. Both are lifted a couple of
# steps in lightness from the vendor's own value (Claude's #d97757, Google's
# #4285f4), because every skin's card running-head is dark -- including the
# manuscript's ultramarine -- and the raw brand colours land at 3.8:1 and 3.3:1
# there, under the 4.5:1 the theming invariant asks of chrome text. The lifted
# pair clears 4.5:1 on all four running-heads while staying plainly Claude
# terracotta and Google blue. A provider with no ink here keeps the default
# gold-dim rule.
PROVIDER_INK: dict[str, str] = {
    "claude": "#e99b81",   # Claude terracotta
    "gemini": "#72a4f7",   # Google blue
}

# The top-bar usage pills wear the same vendor inks, but they sit on the TOP
# BAR (bg_panel), and on a light skin that is vellum, where the lifted inks
# above land near 2:1. A light skin gets these darker cuts of the same two
# hues instead (5.2:1 and 5.3:1 on the manuscript's #f4ead0).
PROVIDER_INK_ON_LIGHT: dict[str, str] = {
    "claude": "#9a4a2c",
    "gemini": "#2a5db0",
}


# Grok's pill only. The model chip stays on the default gold rule: this orchid
# is for the top bar, where it has to stay apart from Claude terracotta,
# Gemini blue and the GPT title ink, on vellum as well as on the dark bars.
GROK_PILL_INK = "#e4b3f5"
GROK_PILL_INK_ON_LIGHT = "#6e2a78"
# Muse's pill only, on the same terms: a teal, because Meta's own blue would
# sit on top of Gemini's.
MUSE_PILL_INK = "#6fd6e8"
MUSE_PILL_INK_ON_LIGHT = "#0b6b7a"
# The lane chip once its work is merged (#CardLane[lane="merged"]): a purple,
# far from the done chip's green.
MERGED_CHIP_BG = "rgba(137,87,229,0.40)"
MERGED_CHIP_BORDER = "#a371f7"


def usage_pill_ink(provider: str) -> str | None:
    """The resting colour of a provider's top-bar usage pill, or None for a
    provider with no ink (the pill then keeps its generic colour).

    Claude and Gemini get their vendor inks. GPT has no vendor colour in the
    app, so its pill wears the running-head's title ink (CARDHEAD_FG, the
    near-white agent name on the dark skins). On a light skin that ink is
    written for an ultramarine running-head and vanishes on the vellum bar,
    so the pill falls back to the chrome's body ink there. Grok wears its
    own orchid and Muse a teal, darker on a light bar."""
    light = bool(getattr(ACTIVE_THEME, "light", False))
    if provider == "codex":
        return Palette.TEXT if light else Palette.CARDHEAD_FG
    if provider == "grok":
        return GROK_PILL_INK_ON_LIGHT if light else GROK_PILL_INK
    if provider == "muse":
        return MUSE_PILL_INK_ON_LIGHT if light else MUSE_PILL_INK
    return (PROVIDER_INK_ON_LIGHT if light else PROVIDER_INK).get(provider)


# The token usage chart's fills (widgets/usage_history_dialog.py). The pill
# inks above are text colours, too light for a filled mark, so each charted
# provider gets a fill of its own hue: Claude's vendor terracotta and a
# steel blue for Codex (its pill ink is a near-white, which reads as gray
# on a bar). Each pair was run through the categorical palette checks
# (lightness band, chroma floor, colour-blind separation, contrast) against
# the dark and the vellum chart surfaces, and passes all of them.
USAGE_CHART_FILL: dict[str, str] = {"claude": "#d97757", "openai": "#6f9ad6"}
USAGE_CHART_FILL_ON_LIGHT: dict[str, str] = {"claude": "#b5573a",
                                             "openai": "#3f6fb5"}


def usage_chart_fill(provider: str) -> str:
    """A provider's fill in the token usage chart (by providers.py key)."""
    light = bool(getattr(ACTIVE_THEME, "light", False))
    table = USAGE_CHART_FILL_ON_LIGHT if light else USAGE_CHART_FILL
    return table.get(provider) or Palette.ACCENT_GOLD


def apply_theme(theme_id: str) -> Theme:
    """Make `theme_id` the active skin: rewrite Palette / ANSI_16 / fonts in
    place. Returns the Theme. Unknown id falls back to the default."""
    global DISPLAY_FONT, BODY_FONT, CONSOLE_FONT, ACTIVE_THEME
    t = THEMES.get(theme_id) or THEMES[DEFAULT_THEME_ID]
    Palette.BG_ROOT = t.bg_root
    Palette.BG_PANEL = t.bg_panel
    Palette.BG_CARD = t.bg_card
    Palette.BG_CONSOLE = t.bg_console
    Palette.BG_INPUT = t.bg_input
    Palette.BG_HOVER = t.bg_hover
    Palette.BG_ACTIVE = t.bg_active
    Palette.BORDER = t.border
    Palette.BORDER_SOFT = t.border_soft
    Palette.ACCENT_GOLD = t.accent_gold
    Palette.ACCENT_GOLD_DIM = t.accent_gold_dim
    Palette.ACCENT_BLUE = t.accent_gold   # legacy alias → primary accent
    Palette.ACCENT_ORANGE = t.accent_focus
    Palette.SELECTION = t.selection
    Palette.GREEN = t.green
    Palette.RED = t.red
    Palette.YELLOW = t.yellow
    Palette.TEXT = t.text
    Palette.TEXT_DIM = t.text_dim
    Palette.TEXT_FAINT = t.text_faint
    Palette.CONSOLE_FG = t.console_fg
    Palette.INPUT_ECHO = t.input_echo
    Palette.SYSTEM_MSG = t.system_msg
    Palette.SELECTION_FG = t.selection_fg
    Palette.BG_CARDHEAD = t.bg_cardhead
    Palette.CARDHEAD_FG = t.cardhead_fg
    Palette.CARDHEAD_SUB = t.cardhead_sub
    Palette.APPNAME_FG = t.appname_fg
    Palette.SCROLL_HOVER = t.scroll_hover
    ANSI_16[:] = list(t.ansi)   # keep the same list object; refresh contents
    DISPLAY_FONT = t.display_font
    BODY_FONT = t.body_font
    CONSOLE_FONT = t.console_font
    ACTIVE_THEME = t
    return t


apply_theme(DEFAULT_THEME_ID)   # populate Palette at import


def _hex_rgb(hex_color: str) -> tuple[int, int, int]:
    """(r, g, b) of a #rrggbb / #rgb color, 0-255."""
    h = hex_color.lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def _rel_luma(hex_color: str) -> float:
    """WCAG relative luminance of a #rrggbb / #rgb color (0=black, 1=white).
    Pure-python so ui_theme stays Qt-free."""
    r, g, b = (c / 255 for c in _hex_rgb(hex_color))
    lin = lambda c: c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
    return 0.2126 * lin(r) + 0.7152 * lin(g) + 0.0722 * lin(b)


def rgba(hex_color: str, alpha: float) -> str:
    """A QSS rgba() of a theme color at `alpha` (0..1), for washes."""
    return "rgba({},{},{},{})".format(*_hex_rgb(hex_color), alpha)


def _check_icon_path(fill_hex: str) -> str:
    """Write a checkmark SVG whose stroke contrasts with `fill_hex` (the checked
    indicator's fill) and return a forward-slashed file path, or "" on failure.

    Qt's stylesheet `image:` renders a file/qsvg url but NOT a `data:` URI
    (verified empirically), so the glyph has to live on disk. It's tiny and
    rewritten per theme. The stroke is black or white -- whichever CONTRASTS
    MORE with the fill (WCAG ratio; the crossover sits near luma 0.18, so most
    accents take the black tick) -- so the check stays legible on ANY skin's
    accent fill."""
    lum = _rel_luma(fill_hex)
    stroke = "#101010" if (lum + 0.05) / 0.05 >= 1.05 / (lum + 0.05) else "#ffffff"
    svg = ("<svg xmlns='http://www.w3.org/2000/svg' width='16' height='16' "
           "viewBox='0 0 16 16'><path d='M3.6 8.4 L6.5 11.4 L12.5 4.6' "
           f"fill='none' stroke='{stroke}' stroke-width='2.2' "
           "stroke-linecap='round' stroke-linejoin='round'/></svg>")
    try:
        d = os.path.join(tempfile.gettempdir(), "aihive-theme")
        os.makedirs(d, exist_ok=True)
        # name by the fill so switching skins never reads a stale color
        path = os.path.join(d, f"check-{fill_hex.lstrip('#')}.svg")
        with open(path, "w", encoding="utf-8") as f:
            f.write(svg)
        return path.replace("\\", "/")
    except OSError:
        return ""


# alpha of the category header's hover wash (build_qss); under 1 so the group
# box drawn beneath the header shows through
CAT_HOVER_ALPHA = 0.11


def build_qss(chrome_family: str = "Segoe UI", console_px: int | None = None) -> str:
    p = Palette
    cpx = int(console_px if console_px else CONSOLE_FONT_PX)
    # the line-mode console follows Options > Terminal font; the chrome's
    # other CONSOLE_FONT readers (activity log, files, lanes) stay on the skin
    line_font = line_console_font()
    # checked-indicator glyph (written to disk; see _check_icon_path). Empty
    # string if the write failed -- the accent fill alone still reads as checked.
    _check_icon = _check_icon_path(p.ACCENT_GOLD)
    check_img = f'image: url("{_check_icon}");' if _check_icon else ""
    # vendor inks for the model chip -- fixed, never skin-derived (PROVIDER_INK)
    claude_ink = PROVIDER_INK["claude"]
    gemini_ink = PROVIDER_INK["gemini"]
    # category hover wash: the body ink at low alpha, so it lightens a dark
    # skin and darkens a light one, and the group box drawn under the header
    # (sidebar.drawRow) still shows through. An opaque BG_HOVER covered that
    # box, so the hovered header looked flatter than the ones beside it
    cat_hover = rgba(p.TEXT, CAT_HOVER_ALPHA)
    # the GitHub sync notice over a workspace: its state's ink as a wash
    sync_ok = rgba(p.GREEN, 0.22)
    sync_warn = rgba(p.ACCENT_ORANGE, 0.22)
    # the Sync with GitHub results window (widgets/sync_results.py): each
    # section's ink, then its badge / pill washes
    sync_ink = {"attention": p.RED, "updated": p.GREEN,
                "unconnected": p.ACCENT_GOLD, "skipped": p.TEXT_DIM,
                "current": p.GREEN}
    sync_sections = "".join(
        f'QLabel#SyncSectionTitle[section="{k}"] {{ color: {c}; }}\n'
        f'QLabel#SyncBadge[section="{k}"] {{ color: {c};'
        f" background: {rgba(c, 0.16)}; border: 1px solid {rgba(c, 0.45)};"
        f" }}\n"
        f'QLabel#SyncPill[section="{k}"] {{ color: {c};'
        f" background: {rgba(c, 0.14)}; border: 1px solid {rgba(c, 0.35)};"
        f" }}\n"
        for k, c in sync_ink.items())
    return f"""
* {{
    font-family: "{chrome_family}";
    font-size: 13px;
    color: {p.TEXT};
    outline: none;
}}
QMainWindow, #PageStack, #CentralBody {{ background: {p.BG_ROOT}; }}
QToolTip {{
    background: {p.BG_PANEL}; color: {p.TEXT};
    border: 1px solid {p.BORDER}; padding: 3px 6px;
}}

/* Right-click / dropdown menus everywhere (terminal copy-paste, card and
   sidebar action menus, top-bar preferences) -- unstyled QMenu falls back to
   the OS native popup (white background), which then collided with the
   theme's own (often light) text color from the `*` rule above and read as
   near-invisible. Themed to match the rest of the chrome instead. */
QMenu {{
    background: {p.BG_PANEL}; color: {p.TEXT};
    border: 1px solid {p.BORDER}; padding: 4px 0;
}}
QMenu::item {{ background: transparent; padding: 5px 28px 5px 14px; }}
QMenu::item:selected {{ background: {p.BG_ACTIVE}; color: {p.TEXT}; }}
QMenu::item:disabled {{ color: {p.TEXT_FAINT}; }}
QMenu::separator {{ height: 1px; background: {p.BORDER}; margin: 4px 6px; }}
QMenu::indicator {{
    width: 14px; height: 14px; margin-left: 4px;
    border-radius: 3px; border: 1px solid {p.BORDER}; background: {p.BG_INPUT};
}}
QMenu::indicator:checked {{
    background: {p.ACCENT_GOLD}; border: 1px solid {p.ACCENT_GOLD};
    {check_img}
}}

/* ---------------------------------------------------------- top bar --- */
#TopBar {{ background: {p.BG_PANEL}; border-bottom: 1px solid {p.ACCENT_GOLD_DIM}; }}
#Logo {{ color: {p.ACCENT_GOLD}; font-size: 17px; font-weight: 700; }}
#AppName {{ font-family: {DISPLAY_FONT}; font-size: 16px; font-weight: 700;
            letter-spacing: 0.5px; color: {p.APPNAME_FG}; }}
#VersionBadge {{
    background: {p.BG_HOVER}; color: {p.TEXT_DIM};
    border: 1px solid {p.BORDER}; border-radius: 3px;
    padding: 1px 6px; font-size: 12px;
}}
/* check for / install an AI Hive update, beside the version it would change */
#AppUpdateBtn {{
    background: transparent; border: 1px solid transparent; border-radius: 3px;
    padding: 1px 6px; color: {p.TEXT_DIM}; font-size: 11px;
}}
#AppUpdateBtn:hover {{
    background: {p.BG_HOVER}; border-color: {p.BORDER}; color: {p.TEXT};
}}
#AppUpdateBtn[attention="true"] {{
    border-color: {p.ACCENT_GOLD}; color: {p.ACCENT_GOLD};
}}
/* "Checking..." / "Up to date" are notices: readable, but no hover frame */
#AppUpdateBtn:disabled, #AppUpdateBtn:disabled:hover {{
    background: transparent; border-color: transparent; color: {p.TEXT_DIM};
}}
#ThemeSelect, #TerminalFontSelect {{
    background: {p.BG_INPUT}; border: 1px solid {p.BORDER}; border-radius: 3px;
    padding: 2px 8px; color: {p.TEXT}; font-size: 11px;
}}
#ThemeSelect:hover, #TerminalFontSelect:hover {{
    border-color: {p.ACCENT_GOLD};
}}
#ThemeSelect QAbstractItemView, #TerminalFontSelect QAbstractItemView {{
    background: {p.BG_PANEL}; border: 1px solid {p.BORDER};
    selection-background-color: {p.BG_ACTIVE}; color: {p.TEXT};
}}

/* ---------------------------------------------------------- sidebar --- */
#Sidebar {{ background: {p.BG_PANEL}; border-right: 1px solid {p.BORDER}; }}
#SidebarTitle {{
    color: {p.ACCENT_GOLD}; font-family: {DISPLAY_FONT}; font-size: 12px;
    letter-spacing: 2px; font-weight: 700;
}}
#WsCount {{ color: {p.TEXT_DIM}; font-size: 11px; font-weight: 700;
    background: {p.BG_HOVER}; border-radius: 8px; padding: 1px 7px; }}
#WsList {{ background: transparent; border: none; }}
#WsList::item {{ background: transparent; border: none; padding: 0; }}
#WsList::item:selected {{ background: transparent; }}
#WsList::item:hover {{ background: transparent; }}

WorkspaceRow {{
    background: transparent;
    border: none;
    border-left: 2px solid transparent;
}}
WorkspaceRow:hover {{ background: {p.BG_HOVER}; }}
/* The SELECTED workspace owns the theme accent: a thick bright bar and an
   accent-colored, bolder name. Nothing else in the sidebar wears the accent
   as a fill (category groups are neutral, see sidebar.drawRow), so the
   current workspace is unmistakable even when other rows are grouped. */
WorkspaceRow[active="true"] {{
    background: {p.BG_ACTIVE};
    border-left: 4px solid {p.ACCENT_GOLD};
}}
WorkspaceRow[active="true"] #WsName {{ color: {p.ACCENT_GOLD}; font-weight: 700; }}
WorkspaceRow[search_hit="true"] {{
    background: rgba(217,178,74,0.20);
    border-left: 3px solid {p.ACCENT_GOLD};
}}
#WsName {{ font-family: {BODY_FONT}; font-size: 16px; font-weight: 600; }}
#WsRenameEdit {{
    background: {p.BG_INPUT}; border: 1px solid {p.ACCENT_BLUE};
    border-radius: 2px; padding: 1px 4px; font-size: 16px;
}}
#WsTreeBtn {{
    background: transparent; border: 1px solid transparent; border-radius: 3px;
    padding: 2px 4px; color: {p.TEXT}; font-size: 15px; font-weight: 900;
}}
#WsTreeBtn:hover {{ background: {p.BG_HOVER}; color: {p.ACCENT_GOLD};
                   border-color: {p.BORDER}; }}
#WsList::branch {{ background: transparent; border: none; }}
#WsQ {{
    background: rgba(217,178,74,0.18); color: {p.YELLOW};
    border: 1px solid {p.YELLOW}; border-radius: 9px;
    font-weight: 800; font-size: 12px; padding: 0; min-width: 18px;
    max-width: 18px; min-height: 18px; max-height: 18px;
}}
#WsQ:hover {{ background: rgba(217,178,74,0.34); }}
/* hourglass + count: agent(s) stopped by the plan usage limit, not yet
   resumed. Gold like #WsAgentLimit/#CardLimitMark (the agent is fine, only
   waiting for the window), never the error red. Deliberately UNBOXED (like
   #WsSched below, unlike #WsQ's fixed pill) and sized up so the glyph itself
   reads at a glance instead of needing a frame around it. */
#WsLimit {{
    background: transparent; border: none; color: {p.ACCENT_GOLD};
    font-weight: 800; font-size: 17px; padding: 0 2px; min-width: 18px;
    min-height: 20px;
}}
#WsLimit:hover {{ background: rgba(217,178,74,0.20); border-radius: 4px; }}
/* stopwatch + count: agent(s) here hold a message queued to be typed in
   later. Deliberately UNBOXED (unlike #WsQ's pill) and sized up so the
   glyph itself reads at a glance instead of needing a frame around it. */
#WsSched {{
    background: transparent; border: none; color: {p.ACCENT_GOLD};
    font-weight: 800; font-size: 17px; padding: 0 2px; min-width: 18px;
    min-height: 20px;
}}
#WsSched:hover {{ background: rgba(217,178,74,0.20); border-radius: 4px; }}
/* gear + count: agent(s) idle but waiting on a background command they
   started to finish. Orange (ACCENT_ORANGE) rather than gold/yellow -- the
   same warm family as the "working" pulse, but a distinct hue so it doesn't
   read as another instance of it. Deliberately UNBOXED, same pattern as
   #WsLimit/#WsSched, and NOT animated (unlike the pulsing AgentCountBadge)
   so it stays visually calmer than "actively working". */
#WsBgShell {{
    background: transparent; border: none; color: {p.ACCENT_ORANGE};
    font-weight: 800; font-size: 17px; padding: 0 2px; min-width: 18px;
    min-height: 20px;
}}
#WsBgShell:hover {{ background: rgba(232,152,58,0.20); border-radius: 4px; }}

/* sidebar search: the magnifier toggle + the overlay input it reveals */
/* the sidebar header's square icon buttons (header_icons paints the icons,
   Sidebar._fit_header sizes them): a wash and a frame on hover */
#SearchBtn, #SyncBtn, #AddCatBtn {{
    background: transparent; border: 1px solid transparent; border-radius: 6px;
    padding: 0;
}}
#SearchBtn:hover, #SyncBtn:hover, #AddCatBtn:hover {{
    background: {p.BG_HOVER}; border-color: {p.BORDER}; }}
/* the notice over a workspace while its folder syncs with GitHub
   (workspace_page.SyncNotice): gold while it works, green when done */
#SyncNotice {{
    background: {p.BG_ACTIVE}; border: 1px solid {p.ACCENT_GOLD};
    border-radius: 6px;
}}
#SyncNotice[state="ok"] {{ background: {sync_ok}; border-color: {p.GREEN}; }}
#SyncNotice[state="warn"] {{ background: {sync_warn};
                            border-color: {p.ACCENT_ORANGE}; }}
#SyncNotice[state="info"] {{ border-color: {p.BORDER}; }}
#SyncNoticeText {{
    background: transparent; color: {p.TEXT}; font-family: {BODY_FONT};
    font-size: 13px; font-weight: 600;
}}
#SyncNotice[state="ok"] #SyncNoticeText {{ color: {p.GREEN}; }}
#SidebarSearch {{
    background: {p.BG_INPUT}; border: 1px solid {p.ACCENT_GOLD};
    border-radius: 3px; padding: 1px 6px; color: {p.TEXT};
    font-family: {BODY_FONT}; font-size: 13px;
}}

/* category headers (collapsible workspace groups) */
/* the primary "add workspace" action: an evident gold "+" (painted by
   header_icons.AddWorkspaceButton) on a filled square */
#AddWsBtn {{
    color: {p.ACCENT_GOLD}; font-size: 18px; font-weight: 800;
    background: {p.BG_ACTIVE};
    border: 1px solid {p.BORDER}; border-radius: 6px; padding: 0;
}}
#AddWsBtn:hover {{
    background: {p.BG_HOVER}; border-color: {p.ACCENT_GOLD};
    color: {p.ACCENT_GOLD};
}}
#WsCategory {{
    background: transparent; border: none;
    border-top: 1px solid {p.BORDER};
}}
/* hover: a translucent wash plus a brighter caret and count. The selected
   workspace keeps the only accent bar, so hover never reads as selection.
   All three key off the hover property CategoryRow sets on enter/leave, not
   :hover, because a parent's :hover does not restyle its children */
#WsCategory[hover="true"] {{ background: {cat_hover}; }}
#CatCaret {{
    background: transparent; border: none; color: {p.TEXT_DIM};
    font-size: 11px; padding: 0 2px;
}}
#CatCaret:hover, #WsCategory[hover="true"] #CatCaret {{
    color: {p.ACCENT_GOLD};
}}
#CatName {{
    font-family: {DISPLAY_FONT}; font-size: 15px; letter-spacing: 1px;
    font-weight: 700; color: {p.ACCENT_GOLD};
}}
#CatCount {{
    color: {p.TEXT_FAINT}; font-size: 10px; font-weight: 700;
    background: {p.BG_ACTIVE}; border-radius: 7px; padding: 0 5px;
}}
#WsCategory[hover="true"] #CatCount {{ color: {p.TEXT_DIM}; }}

/* inline agent rows (a workspace expanded to list its agents, folder-tree
   style): the name sits at the left with its task summary beside it */
#WsAgentRow {{
    background: transparent; border-left: 2px solid transparent;
}}
#WsAgentRow:hover {{ background: {p.BG_HOVER}; }}
#WsAgentRow[waiting="true"] {{
    background: rgba(217,178,74,0.12); border-left: 2px solid {p.YELLOW};
}}
#WsAgentRow[search_hit="true"] {{
    background: rgba(217,178,74,0.22); border-left: 2px solid {p.ACCENT_GOLD};
}}
#WsAgentDot {{ font-size: 10px; }}
#WsAgentName {{ font-family: {BODY_FONT}; font-size: 13px; font-weight: 600; }}
#WsAgentTask {{ color: {p.TEXT_DIM}; font-size: 13px; }}
/* asleep (Options > Free up RAM): a plain gray dot, since no emoji circle
   is gray, and the whole row dimmed a step */
#WsAgentDot[asleep="true"] {{
    color: {p.TEXT_FAINT}; font-size: 15px;
    min-width: 13px; max-width: 13px; qproperty-alignment: AlignCenter;
}}
#WsAgentRow[asleep="true"] #WsAgentName {{ color: {p.TEXT_DIM}; }}
#WsAgentRow[asleep="true"] #WsAgentTask {{ color: {p.TEXT_FAINT}; }}
#WsAgentQ {{ color: {p.YELLOW}; font-size: 14px; font-weight: 800; }}
/* cut off by the usage limit: amber like the "?", but deliberately NOT the
   error red: the agent is fine, it is only waiting for the window to reopen.
   Sized up to match #WsAgentSched beside it -- still an inert label (no
   click of its own; the row itself is the click target), so no hover chrome. */
#WsAgentLimit {{ color: {p.ACCENT_GOLD}; font-size: 16px; }}
/* idle but a background command it started is still running: orange like
   #WsBgShell, distinct from the gold "fine, just waiting" family. A
   QToolButton like #WsAgentSched below (a click opens a menu of what to
   kill), same flat base + hover pill so it reads as clickable rather than
   another status glyph. */
#WsAgentBgShell {{
    background: transparent; border: 1px solid transparent; border-radius: 4px;
    padding: 1px 3px; color: {p.ACCENT_ORANGE}; font-size: 16px;
}}
#WsAgentBgShell:hover {{
    background: rgba(232,152,58,0.20); border-color: {p.ACCENT_ORANGE};
}}
/* a message is queued to be typed into this agent later -- a QToolButton
   (unlike WsAgentQ/WsAgentLimit, which are inert labels), so it needs its own
   flat/borderless base or it grows platform button chrome. Sized up from the
   inert marks beside it and given a hover pill (border appears only on
   hover) so it reads as clickable, not as another status glyph. */
#WsAgentSched {{
    background: transparent; border: 1px solid transparent; border-radius: 4px;
    padding: 1px 3px; color: {p.ACCENT_GOLD_DIM}; font-size: 16px;
}}
#WsAgentSched:hover {{
    color: {p.ACCENT_GOLD}; background: rgba(217,178,74,0.20);
    border-color: {p.ACCENT_GOLD_DIM};
}}

/* inline file explorer rows (a workspace expanded to its VS Code-style file
   tree): a type/folder icon + the name; the revealed row (a file jumped to from
   a conversation Ctrl+click) gets a gold-tinted highlight */
#WsTreeRow {{
    background: transparent; border-left: 2px solid transparent;
}}
#WsTreeRow:hover {{ background: {p.BG_HOVER}; }}
#WsTreeRow[revealed="true"] {{
    background: rgba(217,178,74,0.20); border-left: 2px solid {p.ACCENT_GOLD};
}}
#WsTreeCaret {{ color: {p.TEXT_DIM}; font-size: 10px; }}
#WsTreeIcon {{ font-size: 11px; }}
#WsTreeName {{ font-family: {BODY_FONT}; font-size: 12px; color: {p.TEXT}; }}
#WsTreeRow[dir="true"] #WsTreeName {{ font-weight: 600; }}
#WsTreeMore {{ color: {p.TEXT_FAINT}; font-size: 11px; font-style: italic;
              padding-left: 24px; }}

/* ----------------------------------------------------- terminal card --- */
TerminalCard {{
    background: {p.BG_CARD};
    border: 1px solid {p.BORDER};
    border-radius: 4px;
}}
TerminalCard[focused="true"] {{ border: 1px solid {p.ACCENT_ORANGE}; }}
#CardHeader {{
    background: {p.BG_CARDHEAD};
    border-bottom: 1px solid {p.ACCENT_GOLD_DIM};
    border-top-left-radius: 4px; border-top-right-radius: 4px;
}}
#StatusGlyph {{ color: {p.CARDHEAD_SUB}; font-size: 11px; }}
#StatusGlyph[state="starting"] {{ color: {p.ACCENT_ORANGE}; }}
#StatusGlyph[state="busy"] {{ color: {p.YELLOW}; }}
#StatusGlyph[state="running"] {{ color: {p.GREEN}; }}
#StatusGlyph[state="dead"] {{ color: {p.RED}; }}
#StatusGlyph[state="asleep"] {{ color: {p.TEXT_FAINT}; }}
/* a card asleep to free memory (TerminalCard.sleep_screen): black, with the
   conversation's summary, Claude's recap and the way back in the middle */
#SleepScreen {{ background: #000000; }}
#SleepCaption {{
    color: {p.TEXT_FAINT}; font-family: {BODY_FONT}; font-size: 11px;
    font-weight: 700; letter-spacing: 2px;
}}
#SleepSummary {{
    color: {p.TEXT}; font-family: {BODY_FONT}; font-size: 17px;
    font-weight: 600;
}}
#SleepRecap {{
    color: {p.TEXT_DIM}; font-family: {BODY_FONT}; font-size: 13px;
}}
#SleepSince {{ color: {p.TEXT_DIM}; font-family: {BODY_FONT}; font-size: 12px; }}
#SleepResume {{
    background: transparent; color: {p.ACCENT_ORANGE};
    border: 1px solid {p.ACCENT_ORANGE}; border-radius: 6px;
    padding: 8px 18px; font-family: {BODY_FONT}; font-size: 13px;
}}
#SleepResume:hover {{ background: rgba(232,152,58,0.20); }}
#CardTitle {{ font-family: {DISPLAY_FONT}; font-size: 13px; font-weight: 700;
              color: {p.CARDHEAD_FG}; }}
#CardTitleEdit {{
    background: {p.BG_INPUT}; border: 1px solid {p.ACCENT_BLUE};
    border-radius: 2px; padding: 0px 4px;
    font-family: {DISPLAY_FONT}; font-size: 13px; font-weight: 700;
    color: {p.CARDHEAD_FG};
}}
#CardRole {{ color: {p.CARDHEAD_SUB}; font-size: 11px; }}
/* live model + effort ("Opus 5 . high"), a shade brighter than the role so it
   reads as state rather than another label. The colour is the VENDOR's, set
   from the `provider` property and held across every skin (see PROVIDER_INK);
   a provider with no ink falls through to this gold-dim base. */
#CardModel {{ color: {p.ACCENT_GOLD_DIM}; font-size: 11px; font-weight: 700; }}
#CardModel[provider="claude"] {{ color: {claude_ink}; }}
#CardModel[provider="gemini"] {{ color: {gemini_ink}; }}
#CardTaskSummary {{ color: {p.CARDHEAD_SUB}; font-size: 13px; font-style: italic; }}
#CardTokens {{
    color: {p.CARDHEAD_SUB}; font-size: 12px; font-weight: 700;
    padding: 0px 2px 0px 4px;
}}
/* live "last reply finished at" stamp, same treatment as #CardTokens */
#CardLimitMark {{ color: {p.ACCENT_GOLD}; font-size: 13px; }}
/* the child runs outside its Job Object: a warning, orange like the gear */
#CardJobMark {{ color: {p.ACCENT_ORANGE}; font-size: 13px; font-weight: 800; }}
/* clickable (opens a menu of what to kill) -- transparent by default, like
   #CardSchedule, so it doesn't inherit the platform's default button chrome.
   Pinned to the glyph's width: QToolButton pads text with two spaces on top
   of the generic 8px padding, which made a 47px pill for one gear. */
#CardBgShell {{
    background: transparent; color: {p.ACCENT_ORANGE};
    border: 1px solid transparent; border-radius: 8px; font-size: 13px;
    padding: 0; min-width: 20px; max-width: 20px;
}}
#CardBgShell:hover {{
    background: rgba(232,152,58,0.20); border-color: {p.ACCENT_ORANGE};
}}
/* the deferred-message countdown ("(clock) 12:04"), clickable to change or
   cancel it. Gold like the hourglass beside it: nothing is wrong, something is
   simply scheduled. The MISSED state is the exception and is meant to be
   noticed, so it inverts to a red-tinted pill in primary text (which every
   skin guarantees readable) rather than red ink, which is unreadable on the
   light manuscript header. */
#CardSchedule {{
    background: transparent; color: {p.ACCENT_GOLD};
    border: 1px solid transparent; border-radius: 8px;
    font-size: 11px; font-weight: 700; padding: 0 5px;
}}
#CardSchedule:hover {{
    background: rgba(217,178,74,0.20); border-color: {p.ACCENT_GOLD_DIM};
}}
#CardSchedule[missed="true"] {{
    background: rgba(190,60,60,0.30); color: {p.TEXT};
    border-color: {p.RED};
}}
/* agent lanes: the agent's own git worktree ("(branch glyph) +2 3~"),
   clickable for lane actions. Quiet by default; an OVERLAP with another lane
   or the base turns it into an amber chip and a CONFLICT into a red one, both
   in primary text for the same readability reason as the missed schedule. */
#CardLane, #CardPlannerMark {{
    background: transparent; color: {p.CARDHEAD_SUB};
    border: 1px solid transparent; border-radius: 3px;
    font-size: 11px; font-weight: 700; padding: 0;
}}
#CardLane[lane="overlap"] {{
    background: rgba(232,152,58,0.28); color: {p.TEXT};
    border-color: {p.ACCENT_ORANGE};
}}
#CardLane[lane="conflict"] {{
    background: rgba(190,60,60,0.30); color: {p.TEXT};
    border-color: {p.RED};
}}
/* a "Task done" commit: green, so finished work stands out. A done lane that
   shares a file with another lane keeps the green and gets a yellow border,
   "be aware" rather than amber's "something is wrong". Only a conflict
   outranks done (lanes.LaneView.state). */
#CardLane[lane="done"] {{
    background: rgba(70,170,90,0.30); color: {p.TEXT};
    border-color: {p.GREEN};
}}
#CardLane[lane="done-overlap"] {{
    background: rgba(70,170,90,0.30); color: {p.TEXT};
    border-color: {p.YELLOW};
}}
/* a "Task done" AI Hive could not verify (no finished review of those
   files, or work left uncommitted): a faint green with a dashed amber
   border, "said done, not checked" */
#CardLane[lane="done-unverified"] {{
    background: rgba(70,170,90,0.12); color: {p.TEXT};
    border: 1px dashed {p.ACCENT_ORANGE};
}}
/* shipped: the lane's work is in the base and it holds nothing newer. Purple,
   the colour git hosts give a merged pull request, so "merged" never reads as
   the green of "Task done" (committed, not shipped yet), even from across the
   room. Fixed across skins, like the provider pills: it is a status, not an
   accent. Header ink, not body text: every card head is dark, and the
   manuscript skin's dark body ink is unreadable on this purple. */
#CardLane[lane="merged"] {{
    background: {MERGED_CHIP_BG}; color: {p.CARDHEAD_FG};
    border-color: {MERGED_CHIP_BORDER};
}}
/* after the state rules: equal specificity, so the later rule wins and a
   coloured chip still shows it is clickable */
#CardPlannerMark {{ border-color: {p.CARDHEAD_SUB}; }}
#CardLane:hover, #CardPlannerMark:hover {{ border-color: {p.ACCENT_GOLD_DIM}; }}
/* the "send later" composer: preset delay buttons + the resolved fire time */
#SchedulePreset {{
    background: {p.BG_INPUT}; color: {p.TEXT};
    border: 1px solid {p.BORDER}; border-radius: 3px;
    padding: 3px 9px; font-family: {BODY_FONT}; font-size: 12px;
}}
#SchedulePreset:hover {{
    border-color: {p.ACCENT_GOLD}; color: {p.ACCENT_GOLD};
}}
/* the schedule dialog's In / At / When segments and its All / Any pair */
#ScheduleMode {{
    background: {p.BG_INPUT}; color: {p.TEXT};
    border: 1px solid {p.BORDER}; border-radius: 3px;
    padding: 4px 12px; font-family: {BODY_FONT}; font-size: 12px;
}}
#ScheduleMode:hover {{ border-color: {p.ACCENT_GOLD}; }}
#ScheduleMode:checked {{
    border-color: {p.ACCENT_GOLD}; color: {p.ACCENT_GOLD}; font-weight: 700;
}}
#ScheduleMode:disabled {{ color: {p.TEXT_FAINT}; }}
#EventPreview {{
    background: {p.BG_INPUT}; border: 1px solid {p.BORDER};
    border-radius: 4px;
}}
#EventPreview QLabel, #EventSources {{ background: transparent; }}
#EventProgress {{ color: {p.ACCENT_GOLD}; font-weight: 700; }}
#EventProblem {{ color: {p.RED}; }}
#EventStatus {{ color: {p.TEXT_DIM}; }}
#ScheduleWhen {{
    color: {p.TEXT_DIM}; font-family: {BODY_FONT}; font-size: 12px;
}}
#Console {{
    background: {p.BG_CONSOLE};
    border: none;
    font-family: {line_font};
    font-size: {cpx}px;
    color: {p.CONSOLE_FG};
    selection-background-color: {p.SELECTION};
    selection-color: {p.SELECTION_FG};
    padding: 4px;
}}
#CardInput {{
    background: {p.BG_INPUT};
    border: none; border-top: 1px solid {p.BORDER};
    border-bottom-left-radius: 4px; border-bottom-right-radius: 4px;
    font-family: {line_font};
    font-size: {cpx}px;
    padding: 5px 8px;
    color: {p.CONSOLE_FG};
    placeholder-text-color: {p.TEXT_FAINT};
}}
#CardInput:focus {{ border-top: 1px solid {p.ACCENT_ORANGE}; }}
/* Ctrl+F's find box (terminal_find.py), hanging from the terminal's top edge
   like Chrome's. The query box is borderless inside it, so the generic
   QLineEdit frame and focus ring stay off. */
#TerminalFind {{
    background: {p.BG_PANEL};
    border: 1px solid {p.BORDER}; border-top: none;
    border-bottom-left-radius: 6px; border-bottom-right-radius: 6px;
}}
#TerminalFindInput {{
    background: transparent; border: none; padding: 2px 2px;
    color: {p.TEXT}; placeholder-text-color: {p.TEXT_FAINT};
}}
#TerminalFindCount {{ color: {p.TEXT_DIM}; font-size: 12px; padding: 0 2px; }}
#TerminalFindButton {{ padding: 0; }}
#EmptyState {{ color: {p.TEXT_FAINT}; font-size: 14px; }}

/* ----------------------------------------------------------- buttons --- */
QToolButton {{
    background: transparent;
    border: 1px solid transparent;
    border-radius: 3px;
    padding: 3px 8px;
    color: {p.TEXT_DIM};
}}
QToolButton:hover {{ background: {p.BG_HOVER}; border-color: {p.BORDER}; color: {p.TEXT}; }}
QToolButton:pressed {{ background: {p.BG_ACTIVE}; }}
QToolButton:disabled {{ color: {p.TEXT_FAINT}; }}
/* compact single-glyph buttons live in the ultramarine running-head, so they
   take the head's subtitle color, not the body text color */
#CardClose, #WsDelete,
#CardStart, #CardStop, #CardRestart, #CardAssign, #CardAdopt, #CardJoinLane,
#CardIntegrator, #CardPlanner, #CardReviewers, #CardScheduleSend, #CardRemoteControl,
#CardFontDec, #CardFontInc, #CardMaximize {{
    padding: 3px 6px; font-size: 14px; color: {p.CARDHEAD_SUB};
}}
#CardStart:hover, #CardStop:hover, #CardRestart:hover, #CardAssign:hover,
#CardAdopt:hover, #CardJoinLane:hover, #CardIntegrator:hover, #CardPlanner:hover, #CardReviewers:hover,
#CardScheduleSend:hover, #CardRemoteControl:hover,
#CardFontDec:hover,
#CardFontInc:hover, #CardMaximize:hover {{ color: {p.CARDHEAD_FG}; }}
/* the id rules above outrank QToolButton:disabled, so a tray action the
   agent can't take right now needs its own faded rule */
#CardStart:disabled, #CardStop:disabled, #CardAdopt:disabled,
#CardJoinLane:disabled,
#CardIntegrator:disabled, #CardPlanner:disabled, #CardReviewers:disabled,
#CardRemoteControl:disabled {{ color: {p.TEXT_FAINT}; }}
/* the tray's icons come from the Windows icon font the Options panel's rows
   use (terminal_card._TRAY_ICONS), one stroke and size for the set. Segoe UI
   Symbol is for a system with neither icon font, where the card falls back
   to symbol glyphs; some of those have color-emoji forms (U+25B6, U+23F1),
   and Segoe UI Symbol draws them as one-color outlines that take `color`.
   #CardMaximize paints its own arrows only without the icon font. */
#CardStart, #CardStop, #CardRestart, #CardAssign, #CardAdopt, #CardJoinLane,
#CardIntegrator, #CardPlanner, #CardReviewers, #CardScheduleSend, #CardRemoteControl,
#CardMaximize {{
    font-family: "Segoe Fluent Icons", "Segoe MDL2 Assets", "Segoe UI Symbol";
}}
/* the A-/A+ font steppers stay text (the icon font's own are an A with a
   caret too small to read), a semibold that sits with the line icons
   (later rules win on equal id specificity) */
#CardFontDec, #CardFontInc {{ font-size: 14px; font-weight: 600; }}
/* the close button is square (the card pins it to 24x24), so no side padding */
#CardClose {{ padding: 0px; }}
/* the tray icons are meant to look one size: 16px icons, 14px A-/A+.
   (The close button keeps the 14px above.) */
#CardStop, #CardRestart, #CardAdopt, #CardJoinLane, #CardIntegrator,
#CardPlanner, #CardReviewers, #CardScheduleSend, #CardRemoteControl,
#CardMaximize {{ font-size: 16px; }}
/* the collapsed stand-in for the action tray: faint enough to read as
   chrome, visible enough to say "there is something here to hover" */
#CardToolsHint {{ color: {p.CARDHEAD_SUB}; font-size: 18px; }}
/* the hover tray the card's actions expand into. It FLOATS over the header
   rather than taking layout width (see _HeaderTools), so it has to be opaque
   or the summary underneath reads straight through it. */
#CardToolsTray {{
    background: {p.BG_CARDHEAD};
    border: 1px solid {p.ACCENT_GOLD_DIM};
    border-radius: 4px;
}}
#WsDelete {{ color: {p.TEXT}; font-size: 17px; font-weight: 900; }}
/* the workspace header's trash and terminal: header_icons paints the icon
   centred (PathIconButton sizes the box to the icon and the labelled
   buttons' height). The hover red reaches the icon through
   IconToolButton's hover_ink, not through `color`. */
#WsTrash, #WsTerminal {{ padding: 3px 5px; }}
#GlobalFontBtn {{
    background: transparent; border: 1px solid {p.BORDER}; border-radius: 3px;
    padding: 2px 7px; color: {p.TEXT_DIM}; font-weight: 700;
}}
#GlobalFontBtn:hover {{ border-color: {p.ACCENT_BLUE}; color: {p.TEXT}; }}
/* dim caption text: the Updates panel's version/hint lines and the
   self-update dialog's blocked line */
#RecoveryLabel {{ color: {p.TEXT_DIM}; font-size: 12px; }}
/* The X revealed inside a usage pill on hover, and the + that brings a closed
   pill back. These two are ordinary chrome, so QSS; the pill BODY around them
   is still painted, reading Palette at paint time, because its colour tracks
   utilization as well as the skin. `background: transparent` is load-bearing
   on the X: it sits on the pill's translucent painted fill and must not punch
   a hole in it. */
#UsagePillClose {{
    background: transparent; border: none; padding: 0px;
    color: {p.TEXT_DIM}; font-size: 11px;
}}
#UsagePillClose:hover {{ color: {p.RED}; }}
/* square (TopBar pins its size). PlusButton paints the + itself, centred,
   in these colours; the font matches #AddWsBtn for any text fallback */
#UsageTrackerAdd {{
    background: transparent; border: 1px solid {p.BORDER}; border-radius: 3px;
    padding: 0px; color: {p.TEXT_DIM}; font-size: 18px; font-weight: 800;
}}
#UsageTrackerAdd:hover {{
    background: {p.BG_HOVER}; border-color: {p.ACCENT_GOLD}; color: {p.TEXT};
}}
/* ------------------------------------------------------ options panel --- */
/* A Qt.Popup is a TOP-LEVEL window: it has no ancestor to inherit a background
   from, and an unstyled one paints as an OS-native white rectangle over the
   skin. This rule is load-bearing, not decoration (same trap the QMenu block
   above documents). */
#OptionsPanel {{
    background: {p.BG_PANEL}; border: 1px solid {p.ACCENT_GOLD_DIM};
    border-radius: 4px;
}}
/* row text at the app's 13px body size: at 12px the panel read as a
   smaller, blurrier font than the window behind it */
#OptionsSection {{
    color: {p.TEXT_DIM}; font-size: 12px; font-weight: 700;
    letter-spacing: 0.8px;
}}
#OptionsRowLabel {{ color: {p.TEXT}; font-size: 13px; }}
/* a switch row's icon (options_panel.OptionLabel): one monochrome icon font,
   a shade under the caption, so the column of icons reads as one set */
#OptionsRowIcon {{
    color: {p.TEXT_DIM}; font-family: "Segoe Fluent Icons", "Segoe MDL2 Assets";
    font-size: 14px;
}}
#OptionsSep {{ background: {p.BORDER}; border: none; max-height: 1px; }}
#OptionsColSep {{ background: {p.BORDER}; border: none; max-width: 1px; }}
/* the rows sit in a scroll area inside the popup; the panel's own fill
   must show through it */
#OptionsBody {{ background: transparent; }}
/* secondary actions inside the panel (the Updates door) */
#OptionsAction {{
    background: transparent; border: 1px solid {p.BORDER}; border-radius: 3px;
    padding: 3px 10px; color: {p.TEXT_DIM}; font-size: 13px;
}}
/* the chime rows' note button: as tall as the ToggleSwitch beside it (18px),
   so those two rows keep the same rhythm as the others */
#OptionsAction[compact="true"] {{ padding: 0px 7px; font-size: 12px; }}
#OptionsAction:hover {{
    background: {p.BG_HOVER}; border-color: {p.ACCENT_GOLD}; color: {p.TEXT};
}}
/* the bar button that opens it. `attention` is set when the update pill inside
   has something to report, because a warning parked behind a closed panel is
   no warning at all. */
#OptionsBtn {{
    background: transparent; border: 1px solid {p.BORDER}; border-radius: 3px;
    padding: 3px 9px; color: {p.TEXT_DIM}; font-size: 12px;
}}
#OptionsBtn:hover {{
    background: {p.BG_HOVER}; border-color: {p.ACCENT_GOLD}; color: {p.TEXT};
}}
#OptionsBtn[attention="true"] {{
    border-color: {p.ACCENT_GOLD}; color: {p.ACCENT_GOLD};
}}
/* the event log: its bar button lights up while a question is unanswered */
#EventLogBtn, #PromptsBtn, #ConversationSearchBtn {{
    background: transparent; border: 1px solid {p.BORDER}; border-radius: 3px;
    padding: 3px 9px; color: {p.TEXT_DIM}; font-size: 12px;
}}
#EventLogBtn:hover, #PromptsBtn:hover, #ConversationSearchBtn:hover {{
    background: {p.BG_HOVER}; border-color: {p.ACCENT_GOLD}; color: {p.TEXT};
}}
#EventLogBtn[attention="true"] {{ border-color: {p.YELLOW}; color: {p.YELLOW}; }}
#SavedPromptList, #SavedPromptTargets {{
    background: {p.BG_INPUT}; color: {p.TEXT}; outline: 0;
    border: 1px solid {p.BORDER}; border-radius: 3px;
}}
#SavedPromptList::item {{ padding: 6px 8px; }}
#SavedPromptList::item:hover {{ background: {p.BG_HOVER}; }}
#SavedPromptList::item:selected {{
    background: {p.BG_ACTIVE}; color: {p.ACCENT_GOLD};
}}
#SavedPromptTargets::item {{ padding: 2px 0; }}
#SavedPromptTargets::item:disabled {{ color: {p.TEXT_FAINT}; }}
#SavedPromptTargets::indicator {{
    width: 14px; height: 14px; border-radius: 3px;
    border: 1px solid {p.BORDER}; background: {p.BG_PANEL};
}}
#SavedPromptTargets::indicator:hover {{ border-color: {p.ACCENT_GOLD}; }}
#SavedPromptTargets::indicator:checked {{
    background: {p.ACCENT_GOLD}; border-color: {p.ACCENT_GOLD};
    {check_img}
}}
#SavedPromptTargets::indicator:indeterminate {{
    background: {p.ACCENT_GOLD_DIM}; border-color: {p.ACCENT_GOLD};
}}
#SavedPromptNote {{ color: {p.TEXT_DIM}; }}
#EventLogWindow, #ConversationSearchWindow {{ background: {p.BG_ROOT}; }}
#EventLogList, #ConversationResults {{
    background: {p.BG_ROOT}; border: none; color: {p.TEXT}; outline: 0;
}}
#LogInfoRow {{ background: {p.BG_ROOT}; border-bottom: 1px solid {p.BORDER_SOFT}; }}
#ConversationResults::item {{ border: none; }}
#ConversationPlace {{ color: {p.TEXT}; font-weight: 700; }}
#LogChip, #LogNeedsBtn, #LogScopeBtn {{
    background: {p.BG_HOVER}; border: 1px solid {p.BORDER};
    border-radius: 3px; padding: 3px 8px; color: {p.TEXT_FAINT};
}}
#LogChip:hover, #LogNeedsBtn:hover, #LogScopeBtn:hover {{
    border-color: {p.ACCENT_GOLD};
}}
#LogChip:checked {{ border-color: {p.TEXT_DIM}; color: {p.TEXT}; }}
#LogNeedsBtn:checked {{ border-color: {p.YELLOW}; color: {p.YELLOW}; }}
#LogScopeBtn {{ color: {p.TEXT}; }}
#LogScopeBtn[narrowed="true"] {{ border-color: {p.ACCENT_GOLD}; color: {p.ACCENT_GOLD}; }}
#LogLinkBtn {{
    background: transparent; border: none; padding: 0 6px;
    color: {p.ACCENT_GOLD}; font-size: 12px;
}}
#LogLinkBtn:hover {{ text-decoration: underline; }}
#EventLogScope {{
    background: {p.BG_PANEL}; border: 1px solid {p.BORDER}; border-radius: 4px;
}}
#EventLogScope QTreeWidget {{
    background: {p.BG_PANEL}; border: none; color: {p.TEXT};
}}
/* the startup update gate's report. Deliberately quiet: it exists so an
   update that could NOT apply is answerable at a glance, not to nag. */
#UpdatePill {{
    background: {p.BG_HOVER}; color: {p.TEXT_DIM};
    border: 1px solid {p.BORDER}; border-radius: 3px;
    padding: 1px 6px; font-size: 11px;
}}
#CardClose:hover, #WsDelete:hover, #WsTrash:hover {{
    color: {p.RED}; border-color: {p.RED};
}}
QPushButton {{
    background: {p.BG_HOVER}; border: 1px solid {p.BORDER};
    border-radius: 3px; padding: 5px 14px;
}}
QPushButton:hover {{ border-color: {p.ACCENT_BLUE}; }}
QPushButton:default {{ border-color: {p.ACCENT_BLUE}; }}
QPushButton:disabled {{ color: {p.TEXT_FAINT}; }}

/* ------------------------------------------------- inputs & dialogs --- */
QLineEdit, QSpinBox {{
    background: {p.BG_INPUT}; border: 1px solid {p.BORDER};
    border-radius: 3px; padding: 4px 8px;
}}
QLineEdit:focus, QSpinBox:focus {{ border-color: {p.ACCENT_BLUE}; }}
QLineEdit:disabled, QSpinBox:disabled {{ color: {p.TEXT_FAINT}; }}
/* Any plain QPlainTextEdit/QTextEdit dropped into a dialog (e.g. the
   schedule-message composer) with no objectName of its own used to fall back
   to the platform's native white base + default text color instead of the
   skin, which read as a near-illegible pale-on-white box on every dark
   theme. #Console/#RosterTask keep their own rules below/above (those ARE
   objectName-scoped and win on specificity), this is just the catch-all so a
   future bare text area is never unstyled again. */
QPlainTextEdit, QTextEdit {{
    background: {p.BG_INPUT}; color: {p.TEXT};
    border: 1px solid {p.BORDER}; border-radius: 3px;
    selection-background-color: {p.SELECTION};
    selection-color: {p.SELECTION_FG};
    placeholder-text-color: {p.TEXT_FAINT};
}}
QPlainTextEdit:focus, QTextEdit:focus {{ border-color: {p.ACCENT_BLUE}; }}
QComboBox {{
    background: {p.BG_INPUT}; border: 1px solid {p.BORDER};
    border-radius: 3px; padding: 4px 8px;
    /* Fusion's default list overlays the combo with the current item over
       the box, so near the bottom or on a late item it sits above. 0 makes it
       a plain list that drops below, and flips up only when it can't fit. */
    combobox-popup: 0;
}}
QComboBox:focus {{ border-color: {p.ACCENT_BLUE}; }}
QComboBox QAbstractItemView {{
    background: {p.BG_PANEL}; border: 1px solid {p.BORDER};
    selection-background-color: {p.BG_ACTIVE};
}}
QDialog, QMessageBox, QFileDialog {{ background: {p.BG_PANEL}; }}
QWidget#SyncBody, QScrollArea#SyncScroll {{ background: transparent; }}
QLabel#SyncHeadline {{ color: {p.TEXT}; font-size: 17px; font-weight: 600; }}
QLabel#SyncSectionTitle {{ font-size: 11px; font-weight: 700;
    letter-spacing: 1px; }}
QFrame#SyncRow {{ background: {p.BG_CARD}; border: 1px solid {p.BORDER_SOFT};
    border-radius: 6px; }}
QLabel#SyncRowName {{ color: {p.TEXT}; font-weight: 600; }}
QLabel#SyncRowDetail {{ color: {p.TEXT_DIM}; }}
QLabel#SyncNames {{ color: {p.TEXT}; }}
QLabel#SyncBadge {{ border-radius: 11px; font-weight: 700; font-size: 13px; }}
QLabel#SyncBadge[big="true"] {{ border-radius: 17px; font-size: 20px; }}
QLabel#SyncPill {{ border-radius: 9px; padding: 1px 9px; font-weight: 600; }}
/* a Not connected row's Connect: the one action in the window, in accent */
QPushButton#SyncConnect {{ color: {p.ACCENT_GOLD}; border-color: {p.ACCENT_GOLD};
    padding: 3px 14px; font-weight: 600; }}
QPushButton#SyncConnect:hover {{ background: {p.BG_HOVER}; }}
QPushButton#SyncConnect:disabled {{ color: {p.TEXT_DIM}; border-color: {p.BORDER}; }}
{sync_sections}
QLabel {{ background: transparent; }}
/* Checkboxes: the platform default draws a near-invisible tick. Give it a
   clear box (empty = input surface, checked = accent-filled) and a
   contrast-picked check glyph (black on light accents, white on dark) so the
   tick is obvious on every skin. */
QCheckBox {{ background: transparent; spacing: 7px; }}
QCheckBox::indicator {{
    width: 16px; height: 16px; border-radius: 3px;
    border: 1px solid {p.BORDER}; background: {p.BG_INPUT};
}}
QCheckBox::indicator:hover {{ border-color: {p.ACCENT_GOLD}; }}
QCheckBox::indicator:checked {{
    background: {p.ACCENT_GOLD}; border: 1px solid {p.ACCENT_GOLD};
    {check_img}
}}
QCheckBox::indicator:checked:hover {{ border-color: {p.ACCENT_GOLD}; }}
QCheckBox::indicator:disabled {{
    background: {p.BG_HOVER}; border-color: {p.BORDER};
}}
QCheckBox:disabled {{ color: {p.TEXT_FAINT}; }}
/* Radio buttons: the same box language as the checkbox, round, with an
   accent dot when picked. */
QRadioButton {{ background: transparent; spacing: 8px; }}
QRadioButton::indicator {{
    width: 14px; height: 14px; border-radius: 8px;
    border: 1px solid {p.BORDER}; background: {p.BG_INPUT};
}}
QRadioButton::indicator:hover {{ border-color: {p.ACCENT_GOLD}; }}
QRadioButton::indicator:checked {{
    border: 1px solid {p.ACCENT_GOLD};
    background: qradialgradient(cx:0.5, cy:0.5, radius:0.5, fx:0.5, fy:0.5,
        stop:0 {p.ACCENT_GOLD}, stop:0.5 {p.ACCENT_GOLD},
        stop:0.6 {p.BG_INPUT}, stop:1 {p.BG_INPUT});
}}
QRadioButton:disabled {{ color: {p.TEXT_FAINT}; }}
/* A disabled combo must look it: without this it kept the input surface
   and full text color, so a locked row read as editable. */
QComboBox:disabled {{
    background: {p.BG_PANEL}; color: {p.TEXT_FAINT};
    border-color: {p.BORDER_SOFT};
}}

/* ------------------------------------------- accounts dialog --- */
/* Each provider is a panel like the reviewers dialog's. The selected card
   is a quiet accent tint, not the bright selection blue: one card is
   always selected, and a full-strength fill on every section read as an
   alarm. */
QLabel#AccountsIntro {{ color: {p.TEXT_DIM}; }}
QScrollArea#AccountsScroll, QWidget#AccountsBody {{ background: transparent; }}
QFrame#AccountsSection {{
    background: {p.BG_CARD}; border: 1px solid {p.BORDER_SOFT};
    border-radius: 6px;
}}
QLabel#AccountsProvider {{ font-weight: 600; font-size: 14px; color: {p.TEXT}; }}
QLabel#AccountsChip {{
    color: {p.YELLOW}; border: 1px solid {p.YELLOW}; border-radius: 8px;
    padding: 0px 7px; font-size: 11px;
}}
QLabel#AccountsStatus {{ color: {p.TEXT}; }}
QLabel#AccountsNote {{ color: {p.TEXT_DIM}; font-size: 12px; }}
QLabel#AccountsTarget {{ color: {p.TEXT_DIM}; padding-right: 4px; }}
QPushButton#AccountsAdd {{ padding: 3px 12px; }}
/* one card per login; the selected one (the card the buttons act on) gets
   the accent edge the selected table row had */
QFrame#AccountCard {{
    background: {p.BG_PANEL}; border: 1px solid {p.BORDER_SOFT};
    border-radius: 6px;
}}
QFrame#AccountCard:hover {{ border-color: {p.BORDER}; }}
QFrame#AccountCard:focus {{ border-color: {p.ACCENT_GOLD}; }}
QFrame#AccountCard[selected="true"] {{
    background: {p.BG_ACTIVE}; border: 1px solid {p.ACCENT_GOLD_DIM};
}}
QLabel#AccountName {{ font-weight: 600; color: {p.TEXT}; }}
QLabel#AccountBadge {{
    color: {p.TEXT}; border: 1px solid {p.ACCENT_GOLD_DIM}; border-radius: 8px;
    padding: 0px 7px; font-size: 11px; font-weight: 600;
}}
QLabel#AccountPlan {{
    color: {p.TEXT_DIM}; border: 1px solid {p.BORDER_SOFT}; border-radius: 8px;
    padding: 0px 7px; font-size: 11px;
}}
QLabel#AccountAgents {{ color: {p.TEXT_DIM}; font-size: 12px; }}
QLabel#AccountAgents[none="true"] {{ color: {p.TEXT_FAINT}; }}
QLabel#AccountWho {{ color: {p.TEXT_DIM}; }}
QLabel#AccountWho[state="missing"] {{ color: {p.YELLOW}; }}
QLabel#AccountWho[state="checking"] {{ color: {p.TEXT_FAINT}; font-style: italic; }}
QLabel#AccountUsageNote {{ color: {p.TEXT_DIM}; font-size: 12px; }}
QLabel#AccountUsageNote[checking="true"] {{ color: {p.TEXT_FAINT}; font-style: italic; }}
QPushButton#AccountsHistory {{ padding: 3px 12px; }}

/* ---------------------------------------------- loading notice --- */
/* widgets/loading_notice.py: a read under way, said in words, so a page
   still waiting on its numbers never reads as a page with no data. */
QFrame#LoadingNotice {{
    background: {p.BG_PANEL}; border: 1px solid {p.BORDER_SOFT};
    border-radius: 6px;
}}
QLabel#LoadingTitle {{ font-size: 15px; font-weight: 600; color: {p.TEXT}; }}
QFrame#LoadingNotice[compact="true"] QLabel#LoadingTitle {{ font-size: 13px; }}
QLabel#LoadingDetail {{ color: {p.TEXT_DIM}; font-size: 12px; }}

/* -------------------------------------------- token usage dialog --- */
QScrollArea#UsageScroll, QWidget#UsageBody {{ background: transparent; }}
QLabel#UsageTitle {{ font-size: 18px; font-weight: 600; color: {p.TEXT}; }}
QLabel#UsageSpan, QLabel#UsageNote {{ color: {p.TEXT_DIM}; font-size: 12px; }}
QLabel#UsageCaption {{ color: {p.TEXT_DIM}; font-size: 11px; font-weight: 600; }}
QLabel#UsageCost {{ font-size: 28px; font-weight: 600; color: {p.TEXT}; }}
QLabel#UsageSectionTitle {{ font-weight: 600; color: {p.TEXT}; }}
QLabel#UsageShareName, QLabel#UsageShareValue {{ color: {p.TEXT}; }}
QFrame#UsageTiles {{
    background: {p.BG_PANEL}; border: 1px solid {p.BORDER_SOFT};
    border-radius: 6px;
}}
QFrame#UsageTile {{ border: none; border-right: 1px solid {p.BORDER_SOFT}; }}
QFrame#UsageTile[last="true"] {{ border-right: none; }}
QLabel#UsageTileTitle {{ color: {p.TEXT_DIM}; font-size: 11px; }}
QLabel#UsageTileValue {{ color: {p.TEXT}; font-size: 18px; font-weight: 600; }}
QLabel#UsageTileSub {{ color: {p.TEXT_DIM}; font-size: 11px; }}
QPushButton#UsageSegment {{
    padding: 3px 10px; border-radius: 0px; border: 1px solid {p.BORDER_SOFT};
    background: {p.BG_PANEL}; color: {p.TEXT_DIM};
}}
QPushButton#UsageSegment[edge="first"] {{
    border-top-left-radius: 4px; border-bottom-left-radius: 4px;
}}
QPushButton#UsageSegment[edge="last"] {{
    border-top-right-radius: 4px; border-bottom-right-radius: 4px;
}}
QPushButton#UsageSegment:checked {{
    background: {p.BG_ACTIVE}; color: {p.TEXT}; border-color: {p.ACCENT_GOLD_DIM};
}}
QTableWidget#UsageBreakdown {{
    background: {p.BG_PANEL}; color: {p.TEXT}; border: 1px solid {p.BORDER_SOFT};
    border-radius: 4px; outline: 0;
}}
QTableWidget#UsageBreakdown::item {{ padding: 0px 8px; border: none; }}
QTableWidget#UsageBreakdown QHeaderView::section {{
    background: {p.BG_PANEL}; color: {p.TEXT_DIM}; border: none;
    border-bottom: 1px solid {p.BORDER_SOFT}; padding: 4px 8px;
    font-size: 11px; font-weight: 600;
}}

/* ---------------------- Auto-ship's stages (ship_stages_panel.py) --- */
QScrollArea#ShipStagesScroll, QWidget#ShipStagesBody {{ background: transparent; }}
QTableWidget#ShipStages {{
    background: {p.BG_PANEL}; color: {p.TEXT}; border: 1px solid {p.BORDER_SOFT};
    border-radius: 4px; outline: 0;
}}
QTableWidget#ShipStages::item {{ padding: 0px 8px; border: none; }}
QTableWidget#ShipStages::item:selected {{
    background: {p.BG_ACTIVE}; color: {p.TEXT};
}}
QTableWidget#ShipStages QHeaderView::section {{
    background: {p.BG_PANEL}; color: {p.TEXT_DIM}; border: none;
    border-bottom: 1px solid {p.BORDER_SOFT}; padding: 4px 8px;
    font-size: 11px; font-weight: 600;
}}

/* --------------------------------------- View changes (diff_view.py) --- */
QWidget#DiffWindow {{ background: {p.BG_PANEL}; }}
QLabel#DiffProgress {{ color: {p.TEXT_DIM}; }}
QTreeWidget#DiffFiles {{
    background: {p.BG_INPUT}; border: 1px solid {p.BORDER_SOFT};
    border-radius: 4px; outline: 0; color: {p.TEXT_DIM};
}}
QTreeWidget#DiffFiles::item {{ border: none; color: {p.TEXT_DIM}; }}
QTreeWidget#DiffFiles::item:hover {{ background: {p.BG_HOVER}; }}

/* ------------------------------------------------ reviewers dialog --- */
QLabel#ReviewersIntro {{ color: {p.TEXT_DIM}; }}
QScrollArea#ReviewersScroll, QWidget#ReviewersBody {{ background: transparent; }}
QFrame#ReviewerSection {{
    background: {p.BG_CARD}; border: 1px solid {p.BORDER_SOFT};
    border-radius: 6px;
}}
QLabel#ReviewerSectionTitle, QCheckBox#TeamIntegrator {{
    font-weight: 600; font-size: 14px;
}}
QLabel#ReviewerSectionNote, QLabel#ReviewerChoiceNote {{
    color: {p.TEXT_DIM}; font-size: 12px;
}}
QLabel#ReviewerChoiceNote {{ margin-left: 22px; }}
QLabel#ReviewerOverrideNote {{ color: {p.YELLOW}; font-size: 12px; }}
QRadioButton#ReviewerChoice {{ font-weight: 600; }}
QLabel#ReviewerColumn {{
    color: {p.TEXT_FAINT}; font-size: 11px; font-weight: 600;
}}
QLabel#ReviewerColumn:disabled {{ color: {p.BORDER}; }}
QPushButton#ReviewerAdd {{
    background: transparent; border: 1px dashed {p.BORDER};
    color: {p.TEXT_DIM}; padding: 4px 12px;
}}
QPushButton#ReviewerAdd:hover {{
    border-color: {p.ACCENT_BLUE}; color: {p.TEXT};
}}
QPushButton#ReviewerAdd:disabled {{
    border-color: {p.BORDER_SOFT}; color: {p.TEXT_FAINT};
}}
QToolButton#ReviewerRemove {{ color: {p.TEXT_DIM}; padding: 3px 7px; }}
QToolButton#ReviewerRemove:hover {{
    color: {p.RED}; border-color: {p.RED}; background: transparent;
}}

/* -------------------------------------------------------- scrollbars --- */
QScrollBar:vertical {{
    background: transparent; width: 10px; margin: 0;
}}
QScrollBar::handle:vertical {{
    background: {p.BORDER}; min-height: 24px; border-radius: 5px;
}}
QScrollBar::handle:vertical:hover {{ background: {p.SCROLL_HOVER}; }}
QScrollBar:horizontal {{
    background: transparent; height: 10px; margin: 0;
}}
QScrollBar::handle:horizontal {{
    background: {p.BORDER}; min-width: 24px; border-radius: 5px;
}}
QScrollBar::handle:horizontal:hover {{ background: {p.SCROLL_HOVER}; }}
QScrollBar::add-line, QScrollBar::sub-line {{ width: 0; height: 0; }}
QScrollBar::add-page, QScrollBar::sub-page {{ background: transparent; }}

QScrollArea {{ background: transparent; border: none; }}
#GridHost {{ background: {p.BG_ROOT}; }}

/* ------------------------------------------------ workspace header (v2) --- */
#WorkspaceHeader {{
    background: {p.BG_PANEL}; border-bottom: 1px solid {p.BORDER};
}}
/* floating over the cards in fullscreen it needs a clearer edge than BORDER */
#FullscreenOverlay #WorkspaceHeader {{ border-bottom: 2px solid {p.ACCENT_GOLD}; }}
/* the path takes the buttons' ink and size so the row reads as one weight
   (#HeaderPath stays the dim caption the map and event log use) */
#WsHeaderPath {{ color: {p.TEXT}; }}
#HeaderPath {{ color: {p.TEXT_DIM}; font-size: 12px; }}
#HeaderLanesLabel {{ color: {p.TEXT}; padding-left: 20px; }}
#HeaderLanesLabel[forced="true"] {{ color: {p.TEXT_DIM}; }}
#HeaderLanesHelp {{
    background: transparent; border: 1px solid {p.BORDER};
    border-radius: 8px; padding: 0 5px; color: {p.TEXT_DIM}; font-size: 11px;
}}
#HeaderLanesHelp:hover {{ border-color: {p.ACCENT_BLUE}; color: {p.TEXT}; }}
#RepoOpenButton, #RepoActivityMenuButton {{
    background: {p.BG_HOVER}; border: 1px solid {p.BORDER};
    border-radius: 0; padding: 3px 8px; color: {p.TEXT};
}}
#RepoOpenButton {{
    border-top-left-radius: 3px; border-bottom-left-radius: 3px;
    border-right: 0;
}}
#RepoActivityMenuButton {{
    border-top-right-radius: 3px; border-bottom-right-radius: 3px;
    padding-left: 7px; padding-right: 7px;
}}
#RepoOpenButton:hover, #RepoActivityMenuButton:hover {{
    background: {p.BG_ACTIVE}; border-color: {p.ACCENT_BLUE};
}}
/* Open repo hovered: its right edge is the ▾'s left border (WorkspacePage
   sets seamLit), so light that too or the hover box has no right side */
#RepoActivityMenuButton[seamLit="true"] {{ border-left-color: {p.ACCENT_BLUE}; }}
/* greyed while the folder has no repository (Connect to repo) */
#RepoActivityMenuButton:disabled {{ color: {p.TEXT_FAINT}; }}
/* padding-left leaves room for the line icon header_icons paints */
#GridButton, #MapToggle, #ActivityToggle, #HeaderPlans, #HeaderTests {{
    background: {p.BG_HOVER}; border: 1px solid {p.BORDER};
    border-radius: 3px; padding: 3px 8px 3px 28px; color: {p.TEXT};
}}
#HeaderOpenFolder, #HeaderChangeFolder, #HeaderReviewers, #HeaderNewAgent {{
    background: {p.BG_HOVER}; border: 1px solid {p.BORDER};
    border-radius: 3px; padding: 3px 8px; color: {p.TEXT};
}}
/* a header a little too narrow for the full row trims the side padding
   first (WorkspacePage._fit_header sets `tight`); the icon then sits at
   header_icons.ICON_PAD_TIGHT, so padding-left keeps its 6px gap */
#RepoOpenButton[tight="true"], #HeaderOpenFolder[tight="true"],
#HeaderChangeFolder[tight="true"], #HeaderReviewers[tight="true"],
#HeaderNewAgent[tight="true"] {{ padding: 3px 4px; }}
#RepoActivityMenuButton[tight="true"] {{ padding-left: 4px; padding-right: 4px; }}
#GridButton[tight="true"], #MapToggle[tight="true"],
#ActivityToggle[tight="true"], #HeaderTests[tight="true"],
#HeaderPlans[tight="true"] {{ padding: 3px 4px 3px 24px; }}
/* narrower still drops Map's, Activity's, Tests' and Plans' labels: the icon
   is then centred, so no room is reserved for it */
#MapToggle[compact="true"], #ActivityToggle[compact="true"],
#HeaderTests[compact="true"], #HeaderPlans[compact="true"] {{
    padding: 3px 6px; min-width: 14px;
}}
#GridButton:hover, #MapToggle:hover, #ActivityToggle:hover,
#HeaderOpenFolder:hover, #HeaderChangeFolder:hover,
#HeaderReviewers:hover, #HeaderNewAgent:hover, #HeaderTests:hover,
#HeaderPlans:hover {{ border-color: {p.ACCENT_BLUE}; }}
/* finished work is tested somewhere else than on this PC */
#HeaderTests[away="true"] {{ border-color: {p.GREEN}; color: {p.GREEN}; }}
/* a plan at work here: running, paused, or on hold until the user acts */
#HeaderPlans[plan="running"] {{ border-color: {p.GREEN}; color: {p.GREEN}; }}
#HeaderPlans[plan="ready"] {{ border-color: {p.ACCENT_GOLD}; color: {p.ACCENT_GOLD}; }}
#HeaderPlans[plan="paused"] {{ border-color: {p.YELLOW}; color: {p.YELLOW}; }}
#HeaderPlans[plan="held"] {{ border-color: {p.RED}; color: {p.RED}; }}
#PlanWindow {{ background: {p.BG_ROOT}; }}
#PlanNote {{ color: {p.YELLOW}; }}
#PlanWindow QPushButton:checked {{
    border-color: {p.ACCENT_GOLD}; color: {p.ACCENT_GOLD};
}}
#PlanIntro {{ color: {p.TEXT}; font-size: 14px; }}
#PlanConfirm {{
    border: 1px solid {p.ACCENT_GOLD}; color: {p.ACCENT_GOLD};
    border-radius: 5px; padding: 8px 20px; font-size: 14px; font-weight: 700;
}}
#PlanConfirm:hover {{ background: {p.BG_HOVER}; }}
#PlanConfirm:focus {{ border-color: {p.ACCENT_ORANGE}; }}
#PlanConfirm:disabled {{ color: {p.TEXT_FAINT}; border-color: {p.BORDER_SOFT}; }}
#MarkdownView {{
    background: {p.BG_PANEL}; color: {p.TEXT}; font-size: 14px;
    border: 1px solid {p.BORDER}; border-radius: 8px;
}}
#ActivityToggle:checked {{
    border-color: {p.ACCENT_BLUE}; color: {p.ACCENT_BLUE};
}}
/* Agent/File Map line-type filters: colour-coded to their edge, dimmed when
   toggled off so "showing this kind" reads at a glance */
#MapWriteToggle, #MapReadToggle {{
    background: {p.BG_HOVER}; border: 1px solid {p.BORDER};
    border-radius: 3px; padding: 3px 8px; color: {p.TEXT_FAINT};
}}
#MapWriteToggle:hover, #MapReadToggle:hover {{ border-color: {p.ACCENT_BLUE}; }}
#MapWriteToggle:checked {{
    border-color: {p.ACCENT_GOLD}; color: {p.ACCENT_GOLD};
}}
#MapReadToggle:checked {{ border-color: {p.TEXT_DIM}; color: {p.TEXT}; }}
#GridSelectorPopup {{
    background: {p.BG_PANEL}; border: 1px solid {p.BORDER}; border-radius: 6px;
}}
#GridSelectorPopup QToolButton {{
    background: {p.BG_CARD}; border: 1px solid {p.BORDER}; border-radius: 4px;
    color: {p.TEXT_DIM}; font-size: 10px; padding-top: 26px;
}}
#GridSelectorPopup QToolButton:hover {{ border-color: {p.ACCENT_BLUE}; }}
#GridSelectorPopup QToolButton:checked {{
    border-color: {p.ACCENT_BLUE}; color: {p.TEXT};
}}
#ProviderNote {{ color: {p.TEXT_DIM}; font-size: 11px; }}
#CountStepBtn {{
    padding: 2px 0; min-width: 26px; max-width: 26px; font-size: 14px;
}}
#CountValue {{ font-size: 13px; color: {p.TEXT}; }}

/* -------------------------------------------------- activity panel (v2) --- */
#ActivityPanel {{
    background: {p.BG_PANEL}; border-left: 1px solid {p.BORDER};
}}
#ActivityTitle {{
    color: {p.ACCENT_GOLD}; font-family: {DISPLAY_FONT};
    font-size: 12px; font-weight: 700;
    letter-spacing: 1.5px; padding: 11px 10px 7px 12px;
    border-bottom: 1px solid {p.ACCENT_GOLD_DIM};
}}
#ActivityScroll {{ background: transparent; border: none; }}
#ActivitySection {{
    color: {p.TEXT_DIM}; font-size: 11px; font-weight: 700;
    margin-top: 6px;
}}
#RosterItem {{
    background: {p.BG_CARD}; border: 1px solid {p.BORDER}; border-radius: 4px;
}}
#RosterHead {{ font-size: 12px; }}
#RosterTask {{
    background: {p.BG_INPUT}; border: 1px solid {p.BORDER}; border-radius: 3px;
    padding: 2px 6px; font-size: 11px; color: {p.CONSOLE_FG};
}}
#RosterTask:focus {{ border-color: {p.ACCENT_BLUE}; }}
#ActivityLog, #ActivityFiles, #ActivityLanes {{
    font-family: {CONSOLE_FONT}; font-size: 11px; color: {p.TEXT_DIM};
}}
/* -------------------------------------------------- empty grid slot (v2) --- */
#EmptySlot {{
    background: {p.BG_CARD}; border: 1px dashed {p.BORDER}; border-radius: 4px;
}}
#EmptySlot:hover {{ border: 1px dashed {p.ACCENT_BLUE}; background: {p.BG_HOVER}; }}
#EmptySlotPlus {{ color: {p.TEXT_FAINT}; font-size: 30px; }}
#EmptySlotLabel {{ color: {p.TEXT_FAINT}; font-size: 12px; }}
#EmptySlot:hover #EmptySlotPlus, #EmptySlot:hover #EmptySlotLabel {{
    color: {p.ACCENT_BLUE};
}}
"""


def repolish(widget) -> None:
    """Force QSS re-evaluation after a dynamic property change."""
    style = widget.style()
    style.unpolish(widget)
    style.polish(widget)
    widget.update()
