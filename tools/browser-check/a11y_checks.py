"""Read-only accessibility heuristics past the header (follow-up 115), run on each app screen by
check_screens.py. Not an accessibility audit and no screen reader: README.md says what each check
does and what it does not prove.

- Tab past the header: from the document's first Tab stop (checked), up to TAB_WALK_MAIN stops
  inside `main` (at most TAB_WALK_MAX presses, or until focus wraps or leaves the page), each
  with a visible focus indicator (outline, box-shadow, border or background, on the element or
  an ancestor up to 3 levels, compared with
  the same element once nothing is focused), no stop on a hidden or zero-size element, and the
  count of backward jumps in document order.
- ARIA: valid roles, id references that exist, buttons, links, switches, tabs and menu items
  with an accessible name
  (Chrome's own computation, through the DevTools protocol), live regions recorded.
- Reflow: no horizontal scroll at 375x800, nor at the CSS viewport 200% zoom gives 1280x800; the
  elements sticking out are named by containing block (follow-up 910).
- Text contrast inside `main`, measured in the page (WCAG AA: 4.5:1, 3:1 for large text).

Each function takes the page and a `Screen` (check_screens.py) and adds its own checks; the
caller runs each one guarded, so one failing check never ends the run. Elements are named by
tag, id, role and type, or by a short structural selector; no page text is recorded (a contrast
failure keeps the text's length only: document data shows on some screens, and records are
published).
"""

from __future__ import annotations

from typing import Any

from playwright.sync_api import Page

TAB_WALK_MAIN = 40  # stops inside main judged per screen
TAB_WALK_MAX = 80  # Tab presses at most (the header's stops come first)
CONTRAST_SHOWN = 20  # failures listed per screen and theme (all are counted)
CONTRAST_MAX_ELEMENTS = 5_000

# Kinds of focus indicator counted as visible. A change of text colour or underline alone is
# recorded but not counted (it is easy to miss and is not what the app's focus ring does).
INDICATOR_KINDS = ("outline", "box-shadow", "border", "background")

# The CSS viewport Chrome gives at 200% zoom of a 1280x800 window: 640x400 CSS px. Layout reads
# only CSS px (media queries, percentages, scrollWidth), so this is emulated as a 640x400
# viewport; the device pixel ratio stays 1, which changes only how sharply pixels are drawn.
REFLOW_VIEWPORTS = (
    ("375x800", {"width": 375, "height": 800}, "no horizontal scroll at 375 px wide"),
    (
        "640x400 (200% zoom of 1280x800)",
        {"width": 640, "height": 400},
        "no horizontal scroll at 200% zoom",
    ),
)

TAB_START_CHECK = "Tab past the header: walk starts at the first Tab stop"
TAB_INDICATOR_CHECK = "Tab past the header: focus indicator inside main"
TAB_HIDDEN_CHECK = "Tab past the header: no stop on a hidden element"
TAB_ORDER_CHECK = "Tab order follows the document"
ROLES_CHECK = "ARIA roles valid"
REFS_CHECK = "ARIA id references exist"
NAMES_CHECK = "buttons, links, switches, tabs and menu items have an accessible name"


def contrast_check_name(theme: str) -> str:
    return f"text contrast inside main ({theme})"


# --- shared page helpers ----------------------------------------------------------------------

HELPERS_JS = r"""
  const describe = (el) => {
    let d = el.tagName.toLowerCase();
    if (el.id) d += '#' + el.id;
    if (el.getAttribute('role')) d += '[role=' + el.getAttribute('role').slice(0, 30) + ']';
    if (el.getAttribute('type')) d += '[type=' + el.getAttribute('type') + ']';
    return d;
  };
  // A structural selector from the nearest plain id, `main` or `body`: no text, no classes.
  const path = (el) => {
    const parts = [];
    let n = el;
    for (let depth = 0; n && n.nodeType === 1 && depth < 7; n = n.parentElement, depth++) {
      if (n.id && /^[A-Za-z][\w-]*$/.test(n.id)) {
        parts.unshift('#' + n.id);
        return parts.join(' > ');
      }
      if (n.tagName === 'MAIN' || n === document.body) {
        parts.unshift(n.tagName.toLowerCase());
        return parts.join(' > ');
      }
      let i = 1;
      for (let s = n.previousElementSibling; s; s = s.previousElementSibling) {
        if (s.tagName === n.tagName) i++;
      }
      parts.unshift(n.tagName.toLowerCase() + ':nth-of-type(' + i + ')');
    }
    return '… > ' + parts.join(' > ');
  };
"""


# --- Tab past the header ----------------------------------------------------------------------

# Colours, shared by the contrast check and the focus-indicator rule: any CSS colour as 8-bit
# sRGB with its alpha (drawn on a 1x1 canvas, so oklch, lab, color-mix all resolve), alpha
# blending, WCAG relative luminance and contrast ratio, and the canvas colour (the page's own
# when it sets one, else the browser's: white, or Chrome's dark canvas under a dark scheme).
COLOUR_JS = r"""
  // Any CSS colour (oklch, lab, color-mix, light-dark resolved) as 8-bit sRGB, by drawing it.
  const canvas = document.createElement('canvas');
  canvas.width = canvas.height = 1;
  const ctx = canvas.getContext('2d', {willReadFrequently: true});
  const cache = new Map();
  const rgba = (value) => {
    if (cache.has(value)) return cache.get(value);
    ctx.clearRect(0, 0, 1, 1);
    ctx.fillStyle = 'rgba(0, 0, 0, 0)';
    ctx.fillStyle = value;
    ctx.fillRect(0, 0, 1, 1);
    const d = ctx.getImageData(0, 0, 1, 1).data;
    const out = {c: [d[0], d[1], d[2]], a: d[3] / 255};
    cache.set(value, out);
    return out;
  };
  const blend = (top, under) => ({
    c: top.c.map((v, i) => v * top.a + under.c[i] * (1 - top.a)), a: 1});
  const luminance = (c) => {
    const [r, g, b] = c.map((v) => {
      const s = v / 255;
      return s <= 0.04045 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4;
    });
    return 0.2126 * r + 0.7152 * g + 0.0722 * b;
  };
  const ratioOf = (a, b) => {
    const [hi, lo] = [luminance(a.c), luminance(b.c)].sort((x, y) => y - x);
    return (hi + 0.05) / (lo + 0.05);
  };
  const scheme = getComputedStyle(document.documentElement).colorScheme || '';
  const darkCanvas = /dark/.test(scheme) && (!/light/.test(scheme)
    || matchMedia('(prefers-color-scheme: dark)').matches);
  const CANVAS = darkCanvas ? {c: [18, 18, 18], a: 1} : {c: [255, 255, 255], a: 1};
"""


# One focus-indicator rule for both focus checks: the 8-stop check in check_screens.py (the
# focused style against the same element's once focus moved on) and the Tab walk below (against
# its style once nothing is focused). `snap` reads one element, `chain` the element and up to 3
# ancestors (a ring drawn by a wrapper, :focus-within), and `indicatorKind(was, now)` names the
# first kind of change that counts, element first, as INDICATOR_KINDS lists them (possibly "on
# an ancestor"):
# - an outline drawn (style not none, width > 0, a colour with alpha > 0) that changed;
# - a box-shadow with a layer drawn (a colour with alpha > 0 and a blur, spread or offset not
#   0) that changed;
# - a border or background change whose focused colour has alpha > 0 and at least 3:1 against
#   the unfocused colour (WCAG 2.4.13's change of contrast): a side's focused border colour
#   over the element's background against the unfocused border colour (or the background,
#   where no border was drawn or the side grew); the element's background over what is behind
#   it, both ways. A weaker one is named with its ratio, as "background (1.02:1)", and fails.
#   A background image or gradient that changed counts unmeasured. A border whose colour is the
#   text colour in both states changed with the text: it counts as the text change.
# A text colour or underline change alone is "text colour or underline only" and fails. With
# `now` null (the 8-stop check: focus came back to the same element), only an outline or
# box-shadow drawn on the element can be judged.
INDICATOR_JS = (
    COLOUR_JS
    + r"""
  // What shows behind an element: its own background over its ancestors', down to the canvas.
  const behind = (el) => {
    const layers = [];
    for (let n = el; n; n = n.parentElement) {
      const c = rgba(getComputedStyle(n).backgroundColor);
      if (c.a > 0) layers.push(c);
      if (c.a >= 1) break;
    }
    let out = layers.length && layers[layers.length - 1].a >= 1 ? layers.pop() : CANVAS;
    while (layers.length) out = blend(layers.pop(), out);
    return out.c;
  };
  // A box-shadow with at least one layer drawn: a colour with alpha > 0 and a blur, spread or
  // offset not 0 (Chrome serialises each layer colour first, then its lengths).
  const shadowDrawn = (value) => {
    if (!value || value === 'none') return false;
    const layers = [];
    let depth = 0;
    let part = '';
    for (const ch of value) {
      if (ch === '(') depth++;
      if (ch === ')') depth--;
      if (ch === ',' && depth === 0) { layers.push(part); part = ''; } else part += ch;
    }
    layers.push(part);
    return layers.some((layer) => {
      const text = layer.trim();
      const m = text.match(/^([a-z-]+\([^)]*\)|#[0-9a-f]+|[a-z]+)\s*(.*)$/i);
      const colour = m && !/^-?[0-9.]/.test(m[1]) ? m[1] : 'currentcolor';
      const lengths = [...(m ? m[2] : text).matchAll(/(-?[0-9.]+)px/g)].map((x) => +x[1]);
      return rgba(colour).a > 0 && lengths.some((v) => v !== 0);
    });
  };
  const snap = (el) => {
    const s = getComputedStyle(el);
    const sides = ['Top', 'Right', 'Bottom', 'Left'].map((k) => {
      const style = s['border' + k + 'Style'];
      const width = parseFloat(s['border' + k + 'Width']) || 0;
      const colour = s['border' + k + 'Color'];
      return {drawn: style !== 'none' && style !== 'hidden' && width > 0, width: width,
              style: style, colour: rgba(colour)};
    });
    return {
      outline: [s.outlineStyle, s.outlineWidth, s.outlineColor, s.outlineOffset].join(' '),
      outlineOn: s.outlineStyle !== 'none' && parseFloat(s.outlineWidth) > 0
        && rgba(s.outlineColor).a > 0,
      shadow: s.boxShadow,
      shadowOn: shadowDrawn(s.boxShadow),
      sides: sides,
      // A side with no border drawn is 'none' whatever its colour (currentColor follows text).
      border: sides.map((d) => d.drawn ? [d.style, d.width, d.colour.c, d.colour.a].join(' ')
        : 'none').join(','),
      background: s.backgroundColor + ' ' + s.backgroundImage,
      backgroundImage: s.backgroundImage,
      backgroundAlpha: rgba(s.backgroundColor).a,
      behind: behind(el),
      textColour: rgba(s.color),
      text: [s.color, s.textDecorationLine, s.textDecorationColor, s.textDecorationThickness]
        .join(' '),
    };
  };
  // The element and up to 3 ancestors (a ring drawn by a wrapper, :focus-within).
  const chain = (el) => {
    const out = [];
    for (let n = el, i = 0; n && n !== document.body && i < 4; n = n.parentElement, i++) {
      out.push(snap(n));
    }
    return out;
  };
  const sameColour = (a, b) => a.a === b.a && a.c.every((v, i) => v === b.c[i]);
  const ratioText = (r) => '(' + (Math.floor(r * 100) / 100).toFixed(2) + ':1)';
  // The best border change of one element: {ratio} for a side drawn focused, {text: true} when
  // every changed side follows the text colour, null when no side counts.
  const borderChange = (f, u) => {
    let best = null;
    let followsText = false;
    f.sides.forEach((fs, i) => {
      const us = u.sides[i];
      const same = fs.drawn === us.drawn && (!fs.drawn || (fs.width === us.width
        && fs.style === us.style && sameColour(fs.colour, us.colour)));
      if (same || !fs.drawn || fs.colour.a === 0) return;
      if (us.drawn && fs.width === us.width && sameColour(fs.colour, f.textColour)
          && sameColour(us.colour, u.textColour)) {
        followsText = true;
        return;
      }
      const shown = blend(fs.colour, {c: f.behind, a: 1});
      const before = us.drawn && us.colour.a > 0 && fs.width <= us.width
        ? blend(us.colour, {c: u.behind, a: 1}) : {c: u.behind, a: 1};
      const r = ratioOf(shown, before);
      if (best === null || r > best) best = r;
    });
    if (best !== null) return {ratio: best};
    return followsText ? {text: true} : null;
  };
  const indicatorKind = (was, now) => {
    if (!was || !was.length) return 'none';
    if (!now) {
      if (was[0].outlineOn) return 'outline';
      if (was[0].shadowOn) return 'box-shadow';
      return 'none (no unfocused style to compare)';
    }
    let weak = null;
    let textChange = !!now[0] && was[0].text !== now[0].text;
    for (let k = 0; k < was.length && k < now.length; k++) {
      const f = was[k];
      const u = now[k];
      const where = k === 0 ? '' : ' on an ancestor';
      if (f.outlineOn && f.outline !== u.outline) return 'outline' + where;
      if (f.shadowOn && f.shadow !== u.shadow) return 'box-shadow' + where;
      if (f.border !== u.border) {
        const b = borderChange(f, u);
        if (b && b.text) textChange = true;
        else if (b && b.ratio >= 3) return 'border' + where;
        else if (b && weak === null) weak = 'border ' + ratioText(b.ratio) + where;
      }
      if (f.background !== u.background) {
        if (f.backgroundImage !== u.backgroundImage && f.backgroundImage !== 'none') {
          return 'background' + where;  // an image or gradient: not measured
        }
        if (f.backgroundAlpha === 0) {
          if (weak === null) weak = 'background (transparent)' + where;
        } else {
          const r = ratioOf({c: f.behind, a: 1}, {c: u.behind, a: 1});
          if (r >= 3) return 'background' + where;
          if (weak === null) weak = 'background ' + ratioText(r) + where;
        }
      }
    }
    if (weak !== null) return weak;
    return textChange ? 'text colour or underline only' : 'none';
  };
"""
)

# The element's `chain` while connected, else null (check_screens.py's 8-stop check).
STYLE_CHAIN_JS = "(el) => {" + INDICATOR_JS + " return el.isConnected ? chain(el) : null; }"
# `indicatorKind` of two chains read earlier.
INDICATOR_KIND_JS = "([was, now]) => {" + INDICATOR_JS + " return indicatorKind(was, now); }"

TAB_HELPERS_JS = (
    INDICATOR_JS
    + r"""
  const hiddenWhy = (el) => {
    if (el.closest('[aria-hidden="true"]')) return 'inside aria-hidden';
    if (typeof el.checkVisibility === 'function'
        && !el.checkVisibility({visibilityProperty: true, opacityProperty: true})) {
      return 'not visible (display, visibility or opacity)';
    }
    const r = el.getBoundingClientRect();
    if (r.width <= 1 || r.height <= 1) {
      return 'zero size (' + Math.round(r.width) + 'x' + Math.round(r.height) + ')';
    }
    const de = document.documentElement;
    if (r.right + scrollX <= 0 || r.bottom + scrollY <= 0
        || r.left + scrollX >= de.scrollWidth || r.top + scrollY >= de.scrollHeight) {
      return 'off the page';
    }
    let box = {l: r.left, t: r.top, r: r.right, b: r.bottom};
    for (let n = el.parentElement; n && n !== document.body && n !== de; n = n.parentElement) {
      const s = getComputedStyle(n);
      if (s.overflowX === 'visible' && s.overflowY === 'visible') continue;
      const p = n.getBoundingClientRect();
      box = {l: Math.max(box.l, p.left), t: Math.max(box.t, p.top),
             r: Math.min(box.r, p.right), b: Math.min(box.b, p.bottom)};
      if (box.r - box.l <= 1 || box.b - box.t <= 1) return 'clipped by an overflow box';
    }
    return null;
  };
"""
)

# blur() keeps Chrome's sequential focus navigation starting point where focus was (the 8-stop
# check before this one leaves it about 10 stops in), so the walk would begin there. So a
# temporary element with tabindex 1 is put first in body and focused: Tab from it goes where Tab
# goes on a freshly loaded page (the first tabindex-1 element after it, else the lowest positive
# tabindex, else the first tabindex-0 element). It is removed at the first step. (Removing it
# before the first Tab would leave the starting point at body's start, which skips positive
# tabindex stops: seen in the tests.)
# The first Tab stop expected is read too: the lowest positive tabindex, else the first element
# in document order that is focusable, rendered and has a tabindex of 0 or more.
TAB_INIT_JS = (
    "() => {"
    + HELPERS_JS
    + r"""
  if (document.activeElement) document.activeElement.blur();
  const mark = document.createElement('span');
  mark.tabIndex = 1;
  mark.style.cssText = 'position:fixed;top:0;left:0;width:0;height:0;overflow:hidden';
  document.body.insertBefore(mark, document.body.firstChild);
  mark.focus({preventScroll: true});
  const FOCUSABLE = 'a[href], area[href], button, input:not([type=hidden]), select, textarea,'
    + ' iframe, summary, [tabindex], [contenteditable]:not([contenteditable="false"]),'
    + ' audio[controls], video[controls]';
  const candidates = [...document.querySelectorAll(FOCUSABLE)].filter((el) => el !== mark
    && el.tabIndex >= 0
    && !el.disabled && !el.closest('[inert]')
    && (el.tagName !== 'SUMMARY' || (el.parentElement && el.parentElement.tagName === 'DETAILS'
      && el.parentElement.querySelector(':scope > summary') === el))
    && (typeof el.checkVisibility !== 'function' || el.checkVisibility()));
  const positive = candidates.filter((el) => el.tabIndex > 0)
    .sort((a, b) => a.tabIndex - b.tabIndex);
  const expected = positive[0] || candidates[0] || null;
  window.__browserCheckTab = {stops: [], focused: [], expected: expected,
                              expectedPositive: positive.length > 0, mark: mark};
  return expected ? describe(expected) : null;
}"""
)

TAB_STEP_JS = (
    "() => {"
    + HELPERS_JS
    + TAB_HELPERS_JS
    + r"""
  const W = window.__browserCheckTab;
  if (W.mark) {
    W.mark.remove();
    W.mark = null;
  }
  const el = document.activeElement;
  if (!el || el === document.body || el === document.documentElement) {
    return {end: 'left the page'};
  }
  if (W.stops.length && el === W.stops[0]) return {end: 'wrapped to the first stop'};
  if (W.stops.includes(el)) return {end: 'came back to an earlier stop'};
  const prev = W.stops[W.stops.length - 1];
  let start = null;
  if (!W.stops.length) {
    // 'first': the expected stop; 'before': an element the reader didn't count as tabbable
    // (a scroll container Chrome makes focusable) ahead of it; 'past': stops were skipped.
    if (!W.expected || el === W.expected) start = 'first';
    else if (!W.expectedPositive
        && (W.expected.compareDocumentPosition(el) & Node.DOCUMENT_POSITION_PRECEDING)) {
      start = 'before';
    } else start = 'past';
  }
  const info = {
    start: start,
    element: describe(el),
    in_main: !!el.closest('main, [role="main"]'),
    hidden: hiddenWhy(el),
    positive_tabindex: el.hasAttribute('tabindex') && el.tabIndex > 0,
    backward: !!prev && !!(el.compareDocumentPosition(prev) & Node.DOCUMENT_POSITION_FOLLOWING),
  };
  W.stops.push(el);
  W.focused.push(chain(el));
  return info;
}"""
)

# With nothing focused, each stop's styles against its focused ones: the kind of change seen.
TAB_FINISH_JS = (
    "() => {"
    + TAB_HELPERS_JS
    + r"""
  const W = window.__browserCheckTab;
  if (W.mark) W.mark.remove();
  if (document.activeElement) document.activeElement.blur();
  const kinds = W.stops.map((el, i) => {
    if (!el.isConnected) return 'element removed after focus';
    return indicatorKind(W.focused[i], chain(el));
  });
  delete window.__browserCheckTab;
  return kinds;
}"""
)


def visible_kind(kind: str) -> bool:
    """An indicator kind from `indicatorKind` that counts as visible (a weak border or
    background change carries its ratio, as "background (1.02:1)", and doesn't)."""
    return kind.removesuffix(" on an ancestor") in INDICATOR_KINDS


def _list(items: list[str], most: int = 6) -> str:
    shown = "; ".join(items[:most])
    return shown + (f"; and {len(items) - most} more" if len(items) > most else "")


def tab_walk(page: Page, screen: Any) -> None:
    """Tab past the header (follow-up 115): where the walk starts, then the indicator,
    hidden-stop and order checks."""
    page.mouse.move(0, 0)  # no hover style left on a stop from an earlier check's pointer
    expected = page.evaluate(TAB_INIT_JS)
    stops: list[dict[str, Any]] = []
    ended = f"stopped after {TAB_WALK_MAX} presses"
    for _ in range(TAB_WALK_MAX):
        page.keyboard.press("Tab")
        info = page.evaluate(TAB_STEP_JS)
        if "end" in info:
            ended = info["end"]
            break
        stops.append(info)
        if sum(1 for s in stops if s["in_main"]) >= TAB_WALK_MAIN:
            ended = f"stopped at {TAB_WALK_MAIN} stops inside main"
            break
    kinds = page.evaluate(TAB_FINISH_JS)
    for stop, kind in zip(stops, kinds, strict=True):
        stop["indicator"] = kind
    in_main = [s for s in stops if s["in_main"]]
    tally: dict[str, int] = {}
    for s in in_main:
        tally[s["indicator"]] = tally.get(s["indicator"], 0) + 1
    backward = [s for s in stops if s["backward"]]
    screen.facts["tab_walk"] = {
        "first_stop_expected": expected,
        "first_stop": stops[0]["element"] if stops else None,
        "stops": len(stops),
        "stops_in_main": len(in_main),
        "ended": ended,
        "indicator_kinds_in_main": tally,
        "backward_jumps": len(backward),
        "positive_tabindex": sum(1 for s in stops if s["positive_tabindex"]),
        "main_stops": [{"element": s["element"], "indicator": s["indicator"]} for s in in_main],
    }

    if not stops:
        screen.add(
            TAB_START_CHECK,
            None if expected is None else False,
            f"Tab reached nothing ({ended})"
            + ("" if expected is None else f"; the first Tab stop is {expected}"),
        )
    else:
        first = stops[0]
        screen.add(
            TAB_START_CHECK,
            first["start"] != "past",
            f"began at {first['element']}, the first Tab stop is {expected}: earlier stops skipped"
            if first["start"] == "past"
            else f"began at {first['element']}"
            + (" (ahead of the first counted Tab stop)" if first["start"] == "before" else ""),
        )
    if not in_main:
        screen.add(TAB_INDICATOR_CHECK, None, f"no Tab stop inside main ({ended})")
    else:
        missing = [
            f"{s['element']} ({s['indicator']})"
            for s in in_main
            if not visible_kind(s["indicator"])
        ]
        kinds_text = ", ".join(f"{k} {n}" for k, n in sorted(tally.items()))
        screen.add(
            TAB_INDICATOR_CHECK,
            not missing,
            ("no visible indicator: " + _list(missing))
            if missing
            else f"{len(in_main)} stops inside main ({ended}); {kinds_text}",
        )
    hidden = [f"{s['element']}: {s['hidden']}" for s in stops if s["hidden"]]
    screen.add(
        TAB_HIDDEN_CHECK,
        not hidden if stops else None,
        _list(hidden) if hidden else f"{len(stops)} stops, each visible" if stops else ended,
    )
    onto_hidden = [f"{s['element']}: {s['hidden']}" for s in backward if s["hidden"]]
    order = f"{len(backward)} backward jumps in document order"
    if any(s["positive_tabindex"] for s in stops):
        order += f", {screen.facts['tab_walk']['positive_tabindex']} stops with a positive tabindex"
    screen.add(
        TAB_ORDER_CHECK,
        not onto_hidden if stops else None,
        (order + "; onto a hidden element: " + _list(onto_hidden)) if onto_hidden else order,
    )


# --- ARIA -------------------------------------------------------------------------------------

# WAI-ARIA 1.2 concrete roles, the Graphics module, DPUB-ARIA 1.1 and the ARIA 1.3 roles Chrome
# maps (comment, image, mark, suggestion). Abstract roles (widget, landmark, ...) are invalid.
_ROLE_NAMES = """
    alert alertdialog application article banner blockquote button caption cell checkbox code
    columnheader combobox complementary contentinfo definition deletion dialog directory document
    emphasis feed figure form generic grid gridcell group heading img insertion link list listbox
    listitem log main marquee math menu menubar menuitem menuitemcheckbox menuitemradio meter
    navigation none note option paragraph presentation progressbar radio radiogroup region row
    rowgroup rowheader scrollbar search searchbox separator slider spinbutton status strong
    subscript superscript switch tab table tablist tabpanel term textbox time timer toolbar
    tooltip tree treegrid treeitem
    graphics-document graphics-object graphics-symbol
    comment image mark suggestion
    doc-abstract doc-acknowledgments doc-afterword doc-appendix doc-backlink doc-biblioentry
    doc-bibliography doc-biblioref doc-chapter doc-colophon doc-conclusion doc-cover doc-credit
    doc-credits doc-dedication doc-endnote doc-endnotes doc-epigraph doc-epilogue doc-errata
    doc-example doc-footnote doc-foreword doc-glossary doc-glossref doc-index doc-introduction
    doc-noteref doc-notice doc-pagebreak doc-pagefooter doc-pageheader doc-pagelist doc-part
    doc-preface doc-prologue doc-pullquote doc-qna doc-subtitle doc-tip doc-toc
"""
VALID_ROLES = frozenset(_ROLE_NAMES.split())

ID_REF_ATTRIBUTES = (
    "aria-labelledby",
    "aria-describedby",
    "aria-controls",
    "aria-owns",
    "aria-activedescendant",
    "aria-errormessage",
    "aria-details",
    "aria-flowto",
)

ARIA_JS = (
    "([valid, refs]) => {"
    + HELPERS_JS
    + r"""
  const VALID = new Set(valid);
  const badRoles = [];
  for (const el of document.querySelectorAll('[role]')) {
    const tokens = el.getAttribute('role').trim().toLowerCase().split(/\s+/).filter(Boolean);
    if (!tokens.length) badRoles.push(describe(el) + ': empty role');
    else if (!tokens.some((t) => VALID.has(t))) badRoles.push(describe(el));
  }
  const broken = [];
  const collapsed = [];
  for (const attr of refs) {
    for (const el of document.querySelectorAll('[' + attr + ']')) {
      const ids = (el.getAttribute(attr) || '').split(/\s+/).filter(Boolean);
      const missing = ids.filter((id) => !document.getElementById(id));
      if (!missing.length) continue;
      const what = describe(el) + ' ' + attr + ' -> #' + missing.join(' #').slice(0, 60);
      // A collapsed control may point at content not rendered while closed (Radix does).
      if (attr === 'aria-controls' && el.getAttribute('aria-expanded') === 'false') {
        collapsed.push(what);
      } else {
        broken.push(what);
      }
    }
  }
  const live = [...document.querySelectorAll(
      '[aria-live], [role~="status"], [role~="alert"], [role~="log"], [role~="marquee"],'
      + ' [role~="timer"], output')]
    .filter((el) => (el.getAttribute('aria-live') || '').toLowerCase() !== 'off')
    .map((el) => describe(el) + (el.getAttribute('aria-live')
      ? '[aria-live=' + el.getAttribute('aria-live') + ']' : ''));
  return {bad_roles: badRoles, broken_refs: broken, collapsed_refs: collapsed, live: live};
}"""
)

# Roles whose nameless controls fail. Chrome reports a button with aria-pressed or aria-haspopup
# as `button` too (the author's probe, 2026-12-30, unrecorded), so those are covered. Not asked:
# checkbox, radio, combobox and textbox by role (native inputs are checked by "inputs have an
# accessible name"), option, treeitem, gridcell, and a bare <summary>.
NAMED_ROLES = ("button", "link", "switch", "tab", "menuitem", "menuitemcheckbox", "menuitemradio")


def _describe_node(cdp: Any, backend_id: int) -> str:
    node = cdp.send("DOM.describeNode", {"backendNodeId": backend_id})["node"]
    raw = node.get("attributes") or []
    attrs = dict(zip(raw[::2], raw[1::2], strict=False))
    out = str(node.get("nodeName", "?")).lower()
    if attrs.get("id"):
        out += "#" + attrs["id"][:40]
    if attrs.get("role"):
        out += f"[role={attrs['role'][:30]}]"
    if attrs.get("type"):
        out += f"[type={attrs['type'][:20]}]"
    return out


def nameless_controls(page: Page) -> tuple[dict[str, int], list[str]]:
    """Controls of NAMED_ROLES exposed to assistive technology with an empty accessible name, by
    Chrome's own name computation (DevTools protocol `Accessibility.queryAXTree`; nodes Chrome
    marks ignored, such as hidden ones, are left out). Returns the count per role and the
    nameless elements by tag, id, role and type."""
    cdp = page.context.new_cdp_session(page)
    try:
        root = cdp.send("DOM.getDocument", {"depth": 1})["root"]
        html = next((c for c in root.get("children") or [] if c.get("nodeName") == "HTML"), root)
        counts: dict[str, int] = {}
        nameless: list[str] = []
        for role in NAMED_ROLES:
            nodes = cdp.send(
                "Accessibility.queryAXTree", {"backendNodeId": html["backendNodeId"], "role": role}
            )["nodes"]
            exposed = [n for n in nodes if not n.get("ignored")]
            counts[role] = len(exposed)
            for node in exposed:
                name = str((node.get("name") or {}).get("value") or "").strip()
                if name:
                    continue
                dom = node.get("backendDOMNodeId")
                nameless.append(
                    f"{role} (no DOM node)" if dom is None else _describe_node(cdp, dom)
                )
        return counts, nameless
    finally:
        cdp.detach()


def aria_checks(page: Page, screen: Any) -> None:
    """Roles and id references; live regions recorded, never failed."""
    found = page.evaluate(ARIA_JS, [sorted(VALID_ROLES), list(ID_REF_ATTRIBUTES)])
    bad = found["bad_roles"]
    screen.add(ROLES_CHECK, not bad, ("not an ARIA role: " + _list(bad)) if bad else "all valid")
    broken = found["broken_refs"]
    collapsed = found["collapsed_refs"]
    detail = ("missing: " + _list(broken)) if broken else "every referenced id exists"
    if collapsed:
        detail += f"; {len(collapsed)} collapsed aria-controls to content not rendered (allowed)"
    screen.add(REFS_CHECK, not broken, detail)
    screen.facts["live_regions"] = {"count": len(found["live"]), "regions": found["live"][:20]}


def name_check(page: Page, screen: Any) -> None:
    """Controls of NAMED_ROLES have an accessible name (Chrome's computation)."""
    counts, nameless = nameless_controls(page)
    screen.facts["named_controls"] = counts
    seen = ", ".join(f"{n} {role}" for role, n in counts.items() if n)
    screen.add(
        NAMES_CHECK,
        not nameless,
        ("no accessible name: " + _list(nameless))
        if nameless
        else f"each named: {seen}"
        if seen
        else "no such control exposed",
    )


# --- reflow -----------------------------------------------------------------------------------

# Containment follows the containing block, not the DOM (follow-up 910): an absolutely
# positioned element escapes an `overflow-x: auto` box that is not positioned (the table cells'
# sr-only text before follow-up 900), so it widens the page from inside a box that scrolls on
# its own. An element's containing block here is:
# - in the top layer (an open modal dialog, a popover, a fullscreen element): none of its
#   ancestors; it is the viewport's when fixed (the browser's default), else the page's;
# - `position: absolute`: the nearest ancestor with a position other than static, or one that
#   holds absolute and fixed descendants for another reason: a filter or backdrop-filter, or,
#   unless it is a non-replaced inline box (these don't apply there), a transform,
#   translate, rotate, scale, perspective, `transform-style: preserve-3d`, layout, paint,
#   strict or content containment, `content-visibility: auto`, or `will-change` naming one of
#   transform, translate, rotate, scale, perspective, filter, backdrop-filter or contain;
# - `position: fixed`: the nearest such ancestor (position doesn't count), else the viewport;
# - otherwise the parent. Body and html end a chain.
# `container-type: size` or `inline-size` is not on the list: it applies size and style
# containment, not layout, and Chrome lets an absolute child escape it (seen in a probe; an
# inline-page test pins it).
# Chrome leaves boxes positioned against the viewport out of `scrollWidth`, so an element
# whose chain ends at the viewport (a fixed element, or one inside it) is never named. Any
# other element sticking out is named only if its own containing block doesn't stick out too
# (the outermost only) and no scroll box (overflow-x not visible) that doesn't stick out lies
# on its chain of containing blocks.
REFLOW_JS = (
    "() => {"
    + HELPERS_JS
    + r"""
  const de = document.documentElement;
  const cw = de.clientWidth;
  const sw = de.scrollWidth;
  const wide = [];
  if (sw > cw + 1 && document.body) {
    const end = (n) => !n || n === document.body || n === de;
    const REPLACED = new Set(['IMG', 'VIDEO', 'CANVAS', 'IFRAME', 'EMBED', 'OBJECT', 'INPUT',
                              'SELECT', 'TEXTAREA', 'svg']);
    const WILL = new Set(['transform', 'translate', 'rotate', 'scale', 'perspective', 'filter',
                          'backdrop-filter', 'contain']);
    const not = (v) => (v || 'none') !== 'none';
    const holds = (a, s) => {
      if (not(s.filter) || not(s.backdropFilter)) return true;
      if (s.display === 'inline' && !REPLACED.has(a.tagName)) return false;
      return not(s.transform) || not(s.translate) || not(s.rotate) || not(s.scale)
        || not(s.perspective) || s.transformStyle === 'preserve-3d'
        || /\b(layout|paint|strict|content)\b/.test(s.contain || '')
        || s.contentVisibility === 'auto'
        || (s.willChange || 'auto').split(',').some((t) => WILL.has(t.trim()));
    };
    const topLayer = (el) => ['modal', 'popover-open', 'fullscreen'].some((k) => {
      try { return el.matches(':' + k); } catch (e) { return false; }
    });
    const blocks = new Map();
    // {node, viewport}: node null at the chain's end; viewport true when that end is the window.
    const blockOf = (el) => {
      if (blocks.has(el)) return blocks.get(el);
      const pos = getComputedStyle(el).position;
      let got = {node: el.parentElement, viewport: false};
      if (topLayer(el)) {
        got = {node: null, viewport: pos === 'fixed'};
      } else if (pos === 'absolute' || pos === 'fixed') {
        got = {node: null, viewport: pos === 'fixed'};
        for (let a = el.parentElement; !end(a); a = a.parentElement) {
          const s = getComputedStyle(a);
          if ((pos === 'absolute' && s.position !== 'static') || holds(a, s)) {
            got = {node: a, viewport: false};
            break;
          }
        }
      }
      if (end(got.node)) got = {node: null, viewport: got.viewport};
      blocks.set(el, got);
      return got;
    };
    const chainOf = (el) => {
      const links = [];
      for (let n = el; ;) {
        const b = blockOf(n);
        if (!b.node) return {links: links, viewport: b.viewport};
        links.push(b.node);
        n = b.node;
      }
    };
    const out = (el) => el.getBoundingClientRect().right + scrollX > cw + 1;
    for (const el of document.body.querySelectorAll('*')) {
      if (wide.length >= 5) break;
      const r = el.getBoundingClientRect();
      if (r.width === 0 || r.right + scrollX <= cw + 1) continue;
      const c = chainOf(el);
      if (c.viewport) continue;  // not in scrollWidth
      if (c.links.length && out(c.links[0])) continue;  // the outermost only
      const contained = c.links.some((a) => getComputedStyle(a).overflowX !== 'visible'
        && !out(a));
      if (!contained) {
        wide.push(path(el) + ' (right edge ' + Math.round(r.right + scrollX) + ' px)');
      }
    }
  }
  return {scroll_width: sw, client_width: cw, wide: wide};
}"""
)

SETTLE_JS = (
    """() => new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done)))"""
)


def reflow_check(page: Page, screen: Any, label: str, size: dict[str, int], name: str) -> None:
    """The document is no wider than the window at one of REFLOW_VIEWPORTS (content an inner
    `overflow-x: hidden` or `clip` box cuts off is not seen). Leaves the page at that size: the
    caller puts the viewport back."""
    page.set_viewport_size(size)
    page.evaluate(SETTLE_JS)
    page.wait_for_timeout(50)  # a resize observer's re-render
    page.evaluate(SETTLE_JS)
    got = page.evaluate(REFLOW_JS)
    screen.facts.setdefault("reflow", {})[label] = {
        "scroll_width": got["scroll_width"],
        "client_width": got["client_width"],
    }
    fits = got["scroll_width"] <= got["client_width"] + 1
    detail = f"document {got['scroll_width']} px wide in a {got['client_width']} px window"
    if not fits and got["wide"]:
        detail += "; sticking out: " + _list(got["wide"], 3)
    screen.add(name, fits, detail)


# --- contrast ---------------------------------------------------------------------------------

CONTRAST_JS = (
    "([maxElements]) => {"
    + HELPERS_JS
    + COLOUR_JS
    + r"""
  const main = document.querySelector('main, [role="main"]');
  if (!main) return {no_main: true};

  const skipped = {};
  const skip = (why) => { skipped[why] = (skipped[why] || 0) + 1; };
  const visuallyHidden = (el) => {
    for (let n = el; n && n !== document.body; n = n.parentElement) {
      const s = getComputedStyle(n);
      if (s.clip && s.clip !== 'auto') return true;
      if (/inset\(\s*50%/.test(s.clipPath || '')) return true;
      if (s.overflowX !== 'visible' || s.overflowY !== 'visible') {
        const r = n.getBoundingClientRect();
        if (r.width <= 1 || r.height <= 1) return true;
      }
    }
    return false;
  };
  const below = [];
  let measured = 0;
  let canvasAssumed = 0;
  let lowest = null;
  // `source` is text, value or placeholder; only the text's length is kept, never the text.
  const measure = (el, source, length, pseudo) => {
    if (el.closest('svg')) { skip('text in SVG'); return; }
    if (typeof el.checkVisibility === 'function'
        && !el.checkVisibility({visibilityProperty: true, opacityProperty: true})) return;
    if (visuallyHidden(el)) { skip('visually hidden (for screen readers)'); return; }
    if (el.closest(':disabled, [aria-disabled="true"]')) { skip('disabled control'); return; }
    const s = getComputedStyle(el, pseudo || null);
    let fg = rgba(s.color);
    const fill = s.webkitTextFillColor;
    if (fill && fill !== s.color) {
      const f = rgba(fill);
      if (f.a === 0) { skip('text filled by a background (gradient text)'); return; }
      fg = f;
    }
    if (fg.a === 0) { skip('transparent text'); return; }
    const layers = [];
    let base = null;
    let baseNode = null;
    let opacity = 1;
    let why = null;
    for (let n = el; n; n = n.parentElement) {
      const ns = getComputedStyle(n);
      if (ns.backgroundImage !== 'none') { why = 'over a background image or gradient'; break; }
      if (ns.filter !== 'none' || ns.mixBlendMode !== 'normal'
          || (ns.backdropFilter && ns.backdropFilter !== 'none')) {
        why = 'under a filter or blend mode'; break;
      }
      const bg = rgba(ns.backgroundColor);
      if (bg.a > 0) layers.push(bg);
      if (bg.a >= 1) {
        base = bg;
        baseNode = n;
        break;
      }
      opacity *= parseFloat(ns.opacity);
    }
    // Opacity, a filter or a blend mode on the background or above it mixes text and background
    // with an unknown backdrop: skipped and counted, not measured.
    for (let n = baseNode; !why && n; n = n.parentElement) {
      const ns = getComputedStyle(n);
      if (parseFloat(ns.opacity) < 1) why = 'opacity on or above its background';
      else if (n !== baseNode && (ns.filter !== 'none' || ns.mixBlendMode !== 'normal')) {
        why = 'under a filter or blend mode';
      }
    }
    if (why) { skip(why); return; }
    if (base === null) { base = CANVAS; canvasAssumed++; layers.push(CANVAS); }
    let bg = base;
    for (let i = layers.length - 2; i >= 0; i--) bg = blend(layers[i], bg);
    const shown = blend({c: fg.c, a: fg.a * opacity}, bg);
    const ratio = ratioOf(shown, bg);
    const size = parseFloat(s.fontSize);
    const weight = parseInt(s.fontWeight, 10) || 400;
    const large = size >= 24 || (size >= 18.66 && weight >= 700);
    measured++;
    const where = path(el);
    if (lowest === null || ratio < lowest.ratio) lowest = {ratio: ratio, element: where};
    if (ratio < (large ? 3 : 4.5)) {
      below.push({element: where, ratio: ratio, large: large, source: source,
                  text_length: length});
    }
  };
  const done = new Set();
  const walker = document.createTreeWalker(main, NodeFilter.SHOW_TEXT);
  for (let node = walker.nextNode(); node; node = walker.nextNode()) {
    if (done.size >= maxElements) { skip('past the element limit'); break; }
    if (!node.data.trim()) continue;
    const el = node.parentElement;
    if (!el || done.has(el) || ['SCRIPT', 'STYLE', 'NOSCRIPT', 'TEMPLATE'].includes(el.tagName)) {
      continue;
    }
    done.add(el);
    measure(el, 'text', node.data.replace(/\s+/g, ' ').trim().length, null);
  }
  const fields = main.querySelectorAll(
    'input:not([type=hidden]):not([type=checkbox]):not([type=radio]):not([type=file])'
    + ':not([type=range]):not([type=color]):not([type=image]), textarea, select');
  for (const el of fields) {
    // Neither the value nor the placeholder is recorded: either may be a document's data.
    if ((el.value || '') !== '') measure(el, 'value', el.value.length, null);
    else if (el.getAttribute('placeholder')) {
      measure(el, 'placeholder', el.getAttribute('placeholder').length, '::placeholder');
    }
  }
  below.sort((a, b) => a.ratio - b.ratio);
  return {measured: measured, below: below, below_count: below.length, lowest: lowest,
          skipped: skipped, canvas_assumed: canvasAssumed};
}"""
)


def contrast_check(page: Page, screen: Any, theme: str) -> None:
    """Text inside main against its effective background, in one theme (WCAG AA)."""
    name = contrast_check_name(theme)
    got = page.evaluate(CONTRAST_JS, [CONTRAST_MAX_ELEMENTS])
    if got.get("no_main"):
        screen.add(name, None, "no main landmark to measure")
        return
    below = got["below"]
    lowest = got["lowest"]
    facts = screen.facts.setdefault("contrast", {})
    facts[theme] = {
        "measured": got["measured"],
        "min_ratio": round(lowest["ratio"], 2) if lowest else None,
        "min_element": lowest["element"] if lowest else None,
        "below_aa": [
            {
                "element": b["element"],
                "ratio": round(b["ratio"], 2),
                "large": b["large"],
                "source": b["source"],
                "text_length": b["text_length"],
            }
            for b in below[:CONTRAST_SHOWN]
        ],
        "below_aa_count": got["below_count"],
        "skipped": got["skipped"],
        "canvas_assumed": got["canvas_assumed"],
    }
    if not got["measured"]:
        screen.add(name, None, "no text inside main measured")
        return
    skipped = ", ".join(f"{n} {why}" for why, n in sorted(got["skipped"].items()))
    tail = f"; skipped: {skipped}" if skipped else ""
    if below:
        shown = [
            f"{b['element']} {b['ratio']:.2f}:1{' (large)' if b['large'] else ''}"
            f" ({b['source']}, {b['text_length']} characters)"
            for b in below
        ]
        screen.add(name, False, f"below AA: {_list(shown, 4)}{tail}")
    else:
        screen.add(
            name,
            True,
            f"lowest {lowest['ratio']:.2f}:1 over {got['measured']} text elements{tail}",
        )
