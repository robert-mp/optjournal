"""The stylesheet's tests, which read `static/app.css` as rules rather than as text.

`rules()` parses the file once into each rule's selectors, its declarations and
the at-rules around it, so no assertion depends on how the file is laid out:
whitespace, line breaks, comments and which element the tokens sit on mean
nothing here. Selectors, values and at-rule preludes come back with their
whitespace collapsed, and dropped wherever it carries no meaning (beside a
comma or a combinator, inside brackets), so `.cal > .day` and `.cal>.day` are
one selector to every test.
"""

from __future__ import annotations

import colorsys
import functools
import itertools
import json
import math
import re
import subprocess
from dataclasses import dataclass, field

import pytest
from conftest import ROOT, node, page_themes

STATIC = ROOT / "src" / "optjournal" / "static"


@dataclass(frozen=True)
class Rule:
    """One rule: its selectors, what it declares, and the at-rules around it."""

    selectors: tuple[str, ...]
    decls: dict[str, str]
    #: The enclosing at-rules' preludes, outermost first, or "" at the top level. A
    #: `@font-face` is a rule with no selectors whose `at` ends in its own name.
    at: str
    line: int = field(compare=False)


def _squash(text: str, tight: str) -> str:
    """`text` with each run of whitespace made one space, and none beside a
    character of `tight`, after `(` or before `)`, outside quoted strings."""
    parts = re.split(r"""("[^"]*"|'[^']*')""", text)
    for i in range(0, len(parts), 2):
        part = re.sub(rf" ?([{re.escape(tight)}]) ?", r"\1", re.sub(r"\s+", " ", parts[i]))
        parts[i] = part.replace("( ", "(").replace(" )", ")")
    return "".join(parts).strip()


def _split(text: str, sep: str) -> list[str]:
    """`text` cut at every `sep` outside brackets and quoted strings."""
    parts: list[str] = []
    depth, quote, start = 0, "", 0
    for i, ch in enumerate(text):
        if quote:
            quote = "" if ch == quote else quote
        elif ch in "\"'":
            quote = ch
        elif ch in "([":
            depth += 1
        elif ch in ")]":
            depth -= 1
        elif ch == sep and not depth:
            parts.append(text[start:i])
            start = i + 1
    return [*parts, text[start:]]


def _line(text: str, at: int) -> int:
    return text.count("\n", 0, at) + 1


def _rule(prelude: str, line: int, body: str, groups: list[str]) -> Rule:
    decls: dict[str, str] = {}
    for decl in _split(body, ";"):
        if not decl.strip():
            continue
        prop, colon, value = decl.partition(":")
        if not colon or not prop.strip() or not value.strip():
            raise ValueError(f"app.css line {line}: {decl.strip()!r} is not a declaration")
        prop = prop.strip()
        decls[prop if prop.startswith("--") else prop.lower()] = _squash(value, ",")
    if prelude.startswith("@"):
        return Rule((), decls, " ".join([*groups, prelude]), line)
    selectors = tuple(_squash(one, ",>+~") for one in _split(prelude, ","))
    if not all(selectors) or ";" in prelude:
        raise ValueError(f"app.css line {line}: {prelude!r} is not a selector list")
    return Rule(selectors, decls, " ".join(groups), line)


def parse(css: str) -> list[Rule]:
    """Every rule in `css`, in source order.

    Strict where a browser would quietly drop what follows: a comment that does
    not close, text outside any rule, a declaration with no colon and a brace
    left open each raise, naming the line."""
    if css.count("/*") != css.count("*/"):
        raise ValueError("app.css: a comment does not close, so the rest of the file is in it")
    text = re.sub(r"/\*.*?\*/", lambda found: "\n" * found[0].count("\n"), css, flags=re.S)
    for mark in ("/*", "*/"):
        if mark in text:
            raise ValueError(f"app.css line {_line(text, text.index(mark))}: a stray {mark}")
    found: list[Rule] = []
    groups: list[str] = []
    head: tuple[str, int] | None = None
    start, quote = 0, ""
    for i, ch in enumerate(text):
        if quote:
            quote = "" if ch == quote else quote
        elif ch in "\"'":
            quote = ch
        elif ch == "{":
            if head:
                raise ValueError(f"app.css line {_line(text, i)}: a brace inside a rule")
            prelude = text[start:i].lstrip()
            if prelude.startswith("@") and not prelude.startswith("@font-face"):
                groups.append(_squash(prelude, ",:("))
            else:
                head = prelude.strip(), _line(text, i - len(prelude))
            start = i + 1
        elif ch == "}":
            if head:
                found.append(_rule(*head, text[start:i], groups))
                head = None
            elif text[start:i].strip() or not groups:
                raise ValueError(f"app.css line {_line(text, i)}: "
                                 f"{text[start:i].strip()[:60]!r} sits outside any rule")
            else:
                groups.pop()
            start = i + 1
    if head or groups or quote or text[start:].strip():
        raise ValueError("app.css: the file ends inside a rule, or with text outside one")
    return found


@functools.cache
def rules() -> tuple[Rule, ...]:
    return tuple(parse((STATIC / "app.css").read_text(encoding="utf-8")))


def decls(selector: str, at: str = "") -> dict[str, str]:
    """What the rules naming `selector` inside the at-rule `at` declare (the top
    level by default), a later rule's value winning, as it does for one selector."""
    selector, at = _squash(selector, ",>+~"), _squash(at, ",:(")
    merged: dict[str, str] = {}
    for rule in rules():
        if rule.at == at and selector in rule.selectors:
            merged.update(rule.decls)
    return merged


def theme_ids(rule: Rule) -> list[str]:
    """The themes `rule` declares, when it is a theme block: a top-level rule whose
    every selector is `:root` or a `[data-theme]`. Empty for every other rule."""
    ids = [named[1] for one in rule.selectors
           if (named := re.fullmatch(r'(?:html)?\[data-theme="([\w-]+)"\]', one))]
    whole = len(ids) + rule.selectors.count(":root") == len(rule.selectors)
    return ids if whole and not rule.at else []


def themes() -> dict[str, dict[str, str]]:
    """Each theme's palette, {theme: {name: value}}, the names without their
    dashes so a caller asks for "dim2"."""
    palettes: dict[str, dict[str, str]] = {}
    for rule in rules():
        for theme in theme_ids(rule):
            palettes.setdefault(theme, {}).update(
                {name[2:]: value for name, value in rule.decls.items() if name[:2] == "--"})
    return palettes


def default_theme() -> str:
    """The theme `:root` carries, which dresses a page with no `data-theme`."""
    return next(theme_ids(rule)[0] for rule in rules()
                if ":root" in rule.selectors and theme_ids(rule))


def test_the_theme_registry_is_the_stylesheets_themes():
    """format.js's THEMES is the one list of themes the page's hash, the edition chip
    and the Broker Companion read. Each id has its `[data-theme]` block in app.css and
    each block has its id, and the first is the theme `:root` carries, the one a
    page or a companion with no theme named is drawn in."""
    ids = [theme for theme, _ in page_themes()]
    assert sorted(ids) == sorted(themes()) and len(set(ids)) == len(ids), (ids, sorted(themes()))
    assert ids[0] == default_theme(), f"THEMES opens on {ids[0]}, :root carries {default_theme()}"


def token(name: str) -> str:
    """The custom property `--name`, declared once at the top level outside the
    theme blocks."""
    values = [rule.decls[f"--{name}"] for rule in rules()
              if f"--{name}" in rule.decls and not theme_ids(rule) and not rule.at]
    assert len(values) == 1, f"--{name} is declared {len(values)} times outside the themes"
    return values[0]


def test_the_stylesheet_has_no_text_loose_outside_a_rule():
    """A COMMENT THAT DOES NOT CLOSE TAKES THE REST OF THE FILE WITH IT, quietly.

    A paragraph that lands one line BELOW its `*/` is prose where a selector
    belongs. The browser discards declarations until it resynchronises, so a rule
    such as `.stats` loses its `grid-template-columns` and the dashboard renders as
    a single column. The stylesheet still contains every rule as text, so every
    assertion that searches it with `in` still passes.

    app.css is prose and rules interleaved, a deliberate choice that earns its
    keep and makes this failure routine rather than exotic, so it gets a check of
    its own.
    """
    # `parse` refuses an unclosed comment, a declaration outside any rule and an
    # open brace. What is left is prose a selector list swallowed, and a selector
    # cannot contain a full stop followed by a space, or a sentence.
    prose = [one for rule in rules() for one in rule.selectors
             if re.search(r"\.\s|\bthe\b|\bbecause\b", one)]
    assert not prose, (
        f"prose is sitting where a selector belongs, so a comment above it did "
        f"not close: {prose}"
    )


def specificity(selector: str) -> tuple[int, int, int]:
    """(ids; classes, attributes and pseudo-classes; elements and pseudo-elements).
    `:is()`, `:not()` and `:has()` count as their most specific argument, and
    `:where()` as nothing."""
    ids = classes = elements = 0
    pos = 0
    while pos < len(selector):
        token = re.match(r"::?[\w-]+\(?|[.#][\w-]+|\[[^\]]*\]|[a-zA-Z][\w-]*|.", selector[pos:])[0]
        pos += len(token)
        if token.endswith("("):
            depth, end = 1, pos
            while depth:
                depth += {"(": 1, ")": -1}.get(selector[end], 0)
                end += 1
            argument, pos = selector[pos:end - 1], end
            if token in (":is(", ":not(", ":has("):
                most = max(specificity(one) for one in _split(argument, ","))
                ids, classes, elements = ids + most[0], classes + most[1], elements + most[2]
            elif token != ":where(":
                classes += 1
        elif token[0] == "#":
            ids += 1
        elif token[0] in ".[" or (token[0] == ":" and token[:2] != "::"):
            classes += 1
        elif token[:2] == "::" or token[0].isalpha():
            elements += 1
    return ids, classes, elements


@pytest.mark.parametrize("sold", [".zlad td.zcbot", ".zlad tbody td.zpbot"])
def test_a_sold_level_past_the_ladders_end_draws_no_border_under_its_last_row(sold):
    """A sold level beyond the last strike puts `zcbot`/`zpbot` on the last row, and
    the footer's own top border closes the table there. The rule that drops the last
    row's bottom border has to outrank the sold line's, or both draw 1px apart.
    Computed style is not reachable from the node page stand-ins, so this reads the
    cascade the way the neighbouring checks do."""
    line = specificity(sold)
    last_row = [specificity(one) for rule in rules() if rule.decls.get("border-bottom") == "0"
                for one in rule.selectors if ".zlad" in one and ":last-child td" in one]
    assert last_row and max(last_row) > line, (
        f"nothing outranks `{sold}` {line} to zero the last row's bottom border: {last_row}")


def _lum(hex_colour: str) -> float:
    parts = [int(hex_colour[i : i + 2], 16) / 255 for i in (1, 3, 5)]
    chan = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in parts]
    return 0.2126 * chan[0] + 0.7152 * chan[1] + 0.0722 * chan[2]


def _ratio(fg: str, bg: str) -> float:
    a, b = _lum(fg), _lum(bg)
    hi, lo = max(a, b), min(a, b)
    return (hi + 0.05) / (lo + 0.05)


def _over(top: tuple[float, ...], alpha: float, ground: str) -> str:
    """`top` at `alpha` over the hex `ground`, as a hex."""
    below = [int(ground[i : i + 2], 16) for i in (1, 3, 5)]
    return "#" + "".join(f"{round(t * alpha + b * (1 - alpha)):02x}"
                         for t, b in zip(top, below, strict=False))


def _hex_rgb(colour: str) -> tuple[int, int, int]:
    return (int(colour[1:3], 16), int(colour[3:5], 16), int(colour[5:7], 16))


def test_muted_text_meets_wcag_aa_in_every_theme_on_every_surface():
    """--dim2 dresses the footer and every explanatory caption, the prose a
    newcomer reads first, so it must meet the 4.5:1 that 12px body text requires
    on every surface.

    Computed rather than pinned to a hex, so re-tuning a palette is free while
    regressing legibility is not, and run over EVERY theme. A theme is a whole
    new set of these ratios, so a prettier ground that nobody can read must not
    be able to ship.
    """
    palettes = themes()
    assert len(palettes) >= 2, f"expected several theme blocks, found {sorted(palettes)}"
    for theme, palette in palettes.items():
        for surface in ("bg", "panel", "panel2"):
            ratio = _ratio(palette["dim2"], palette[surface])
            assert ratio >= 4.5, (
                f"{theme}: --dim2 ({palette['dim2']}) is {ratio:.2f}:1 on "
                f"--{surface} ({palette[surface]}), below the 4.5:1 WCAG AA needs "
                f"for 12px text. Lighten --dim2 for that theme."
            )


def test_text_on_an_accent_fill_is_readable_in_every_theme():
    """A label sitting ON a filled control, which is not the same question as
    text on a surface. The currency toggle's active label wears --onaccent on
    --accentlit2, and every theme's pair must clear 4.5:1.

    The gradient's DARKER stop is the binding case, since the label has to hold
    up across the whole fill rather than at its lightest point.
    """
    for theme, palette in themes().items():
        for fg, bg in (("accentfg", "accent"), ("onaccent", "accentlit2"),
                       ("edfg", "edbg")):
            ratio = _ratio(palette[fg], palette[bg])
            assert ratio >= 4.5, (
                f"{theme}: --{fg} ({palette[fg]}) is {ratio:.2f}:1 on --{bg} "
                f"({palette[bg]}), below 4.5:1 -- that label sits directly on "
                f"that fill"
            )


def test_the_selected_tab_separates_from_an_unselected_one_in_every_theme():
    """A rail where the current destination does not stand out is a navigation bar
    that has stopped saying where you are.

    The two tiles' fills are read off their rules, `.railtile` at rest and
    `.tab.on .railtile` current, and the separation is the ratio between the
    resting fill and every colour the current one paints: a gradient separates
    only as far as its stop nearest the resting fill. Every text-contrast figure
    can pass while a selected tab barely separates from its neighbours, so this
    is a check of its own.

    2.8 is a floor for a decorative separation rather than a legibility
    threshold, and it is no theme's own figure, so retuning one theme does not
    fail the others.
    """
    def painted(selector: str) -> list[str]:
        return re.findall(r"var\(--([\w-]+)\)", decls(selector)["background"])

    (rest,) = painted(".railtile")
    for theme, palette in themes().items():
        ratio, name = min((_ratio(palette[name], palette[rest]), name)
                          for name in painted(".tab.on .railtile"))
        assert ratio >= 2.8, (
            f"{theme}: --{name} ({palette[name]}) is only {ratio:.2f}:1 against "
            f"--{rest} ({palette[rest]}), so where the selected rail tile paints it "
            f"barely differs from an unselected one. Lighten --{name}, but check "
            f"--accentfg still clears 4.5 on it, the two pull opposite ways"
        )


#: The rule that mutes a Daily reading. Keyed on the cell holding a reading rather
#: than the dash for a missing one, which is the distinction the column is drawing.
#: Keyed on `.signed`, it would let a reading of 0.0 through at full strength.
_DAILY_MUTED = ".wtab td.wdaily.reading"


def test_the_watchlists_muted_daily_figure_meets_aa_in_every_theme():
    """The Daily column is muted with `opacity` unless the reading is
    strengthening, and a muted figure must still meet AA. The opacity is read from
    the rule and recomputed for both signs, and for the plain foreground a reading
    of zero wears, on every surface a row can sit on: the card, the hover ground,
    and the open row's gradient stops.
    """
    assert "opacity" not in decls(".wtab td.wdaily"), (
        "the whole cell is dimmed, including the --dim dash for a missing reading")
    muted = decls(_DAILY_MUTED).get("opacity")
    assert muted, "the muted daily figure has no opacity rule to check"
    alpha = float(muted)
    for theme, palette in themes().items():
        for sign in ("ok", "bad", "fg"):
            for surface in ("panel", "bg2", "seg1", "seg2"):
                seen = _over(_hex_rgb(palette[sign]), alpha, palette[surface])
                ratio = _ratio(seen, palette[surface])
                assert ratio >= 4.5, (
                    f"{theme}: --{sign} at opacity {alpha} reads {ratio:.2f}:1 on "
                    f"--{surface}, below AA for the 13px Daily figure")


def test_a_daily_reading_of_zero_is_muted_like_every_other_reading():
    """A figure that prints as zero carries no sign class (deliberately, because
    the hue and the "+" are both claims about a sign it does not have). Muting
    keyed on `.signed` would leave a reading of 0.0 the one number in the column
    at full strength, wearing the emphasis this column keeps for a strengthening
    one. So the rule is keyed on a cell holding a reading rather than the dash for
    a missing one.
    """
    assert "opacity" in decls(_DAILY_MUTED), (
        "the Daily column is no longer muted by whether the cell holds a reading")
    # The view sets `reading` on a cell holding one, the zero included and the dash
    # left out (tests/frontend/watch-view.test.mjs). And the strengthening reading
    # still wins, by specificity.
    strong = ".wtab tbody td.wdaily.strong"
    assert decls(strong).get("opacity") == "1", "a strengthening reading is muted too"
    assert specificity(strong) > specificity(_DAILY_MUTED), (
        "the muting rule outranks the strengthening reading, which then renders muted")


def test_the_expected_moves_edges_stand_out_on_both_sides_in_every_theme():
    """The expected move is a faint band between two dashed edges on the replay's
    ground, and its legend key is a run of the same marks. The band is faint on
    purpose; the edges are what a reader finds the range by, so as they composite
    (the rule's own opacity over each ground) they meet the 3:1 WCAG asks of a
    graphic a reader needs, against the ground outside the band and the band
    inside it."""
    assert decls(".replay").get("background") == "var(--bg2)", decls(".replay")
    edge, band = decls(".replay .emedge"), decls(".replay .emband")
    stroke = re.fullmatch(r"var\(--([a-z0-9]+)\)", edge.get("stroke", ""))
    fill = re.fullmatch(r"var\(--([a-z0-9]+)\)", band.get("fill", ""))
    assert stroke and fill, (edge, band)
    for theme, palette in themes().items():
        inside = _over(_hex_rgb(palette[_named_colour(fill[1])]),
                       float(band.get("opacity", "1")), palette["bg2"])
        for side, ground in (("--bg2", palette["bg2"]), ("the band", inside)):
            seen = _over(_hex_rgb(palette[_named_colour(stroke[1])]),
                         float(edge.get("opacity", "1")), ground)
            ratio = _ratio(seen, ground)
            assert ratio >= 3, (
                f"{theme}: the expected move's edge (--{stroke[1]}) reads {ratio:.2f}:1 "
                f"on {side}, below the 3:1 a graphic needs")


def _hue_gap(one: str, other: str) -> float:
    """The angle between two hex colours' hues, 0 to 180 degrees."""
    hues = [colorsys.rgb_to_hls(*(c / 255 for c in _hex_rgb(h)))[0] * 360 for h in (one, other)]
    gap = abs(hues[0] - hues[1])
    return min(gap, 360 - gap)


def test_the_expected_moves_edges_are_a_colour_no_other_mark_on_the_replay_wears():
    """Two dashed lines in one hue read as one kind of line, so the expected move's
    edges must stand apart from every other mark on the replay chart: the strike
    lines by side, the entry and exit rules and the price line. Standing apart is
    a hue 60 degrees away or a luminance ratio of 1.5, measured on the colours
    the rules name."""
    edge = re.fullmatch(r"var\(--([a-z0-9]+)\)", decls(".replay .emedge")["stroke"])
    marks = {selector: re.fullmatch(r"var\(--([a-z0-9]+)\)", decls(selector)["stroke"])
             for selector in (".replay .sk.put", ".replay .sk.call", ".replay .edge",
                              ".replay .pxline")}
    assert edge and all(marks.values()), (edge, marks)
    for theme, palette in themes().items():
        mine = palette[_named_colour(edge[1])]
        for selector, name in marks.items():
            theirs = palette[_named_colour(name[1])]
            gap, ratio = _hue_gap(mine, theirs), _ratio(mine, theirs)
            assert gap >= 60 or ratio >= 1.5, (
                f"{theme}: the expected move's edge (--{edge[1]}) is {gap:.0f} degrees "
                f"and {ratio:.2f}:1 from {selector} (--{name[1]}), too near to tell apart")


def test_the_0dte_tile_labels_meet_aa_on_their_washes_in_every_theme():
    """"Points from SPX" and its neighbours sit on the pad's call or put wash
    over --bg2, so they are measured against the wash as it composites, for
    whichever name the rule uses."""
    name = re.fullmatch(r"var\(--([a-z0-9]+)\)",
                        decls(".zcalc .zpad .zread .zk").get("color", ""))
    assert name, "the tile label's colour is not a theme name"
    for theme, palette in themes().items():
        for wash in ("callwash", "putwash"):
            *rgb, alpha = _wash(palette, wash)
            ground = _over(tuple(rgb), alpha, palette["bg2"])
            ratio = _ratio(palette[_named_colour(name.group(1))], ground)
            assert ratio >= 4.5, (
                f"{theme}: --{name.group(1)} is {ratio:.2f}:1 on --{wash} over "
                f"--bg2, below AA for a 10px label")


def _named_colour(name: str) -> str:
    """The palette name `name` stands for: itself, or the theme colour a role in the
    token block reads."""
    if name in themes()[default_theme()]:
        return name
    role = re.fullmatch(r"var\(--(\w+)\)", token(name))
    assert role, f"--{name} is neither a theme colour nor a role reading one"
    return role[1]


def _wash(palette: dict[str, str], wash: str) -> tuple[float, ...]:
    """A wash as the rgba it draws: its hue, from the theme, at the share of it the
    token block mixes with transparent."""
    mixed = re.fullmatch(r"color-mix\(in srgb,var\(--(\w+)\) (\d+)%,transparent\)", token(wash))
    assert mixed, f"--{wash} is not a share of a theme hue: {token(wash)}"
    return (*_hex_rgb(palette[mixed[1]]), int(mixed[2]) / 100)


def test_each_wash_is_its_hue_and_its_fallback_draws_the_same():
    """A put or call wash is the right's own hue, faint, so retuning `--put` retunes
    the put wash. A browser without `color-mix()` reads the fallback block, and each
    of its values must be what the mix draws in that theme, or that browser shows the
    old hue."""
    fallback = [rule for rule in rules()
                if rule.at.startswith("@supports not") and "color-mix" in rule.at]
    assert fallback, "no fallback for a browser without color-mix()"
    drawn = {}
    for rule in fallback:
        for one in rule.selectors:
            theme = re.search(r'"(\w+)"', one)
            if theme:
                drawn[theme[1]] = rule.decls
    palettes = themes()
    assert set(drawn) == set(palettes), (sorted(drawn), sorted(palettes))
    for theme, palette in palettes.items():
        for wash in ("putwash", "callwash"):
            r, g, b, a = _wash(palette, wash)
            assert drawn[theme][f"--{wash}"] == f"rgba({r},{g},{b},{a:g})".replace("0.", "."), (
                theme, wash, drawn[theme][f"--{wash}"])


def test_every_theme_declares_the_same_palette():
    """A theme is a SWAP, not a patch.

    A block that declares only some of the names inherits the rest from `:root`,
    so a half-written theme renders one palette's chrome on another's ground,
    silently, and only on whichever panels happen to use the missing names.
    """
    palettes, default = themes(), default_theme()
    base = set(palettes[default])
    assert len(base) > 30, f"the base palette looks truncated: {len(base)} names"
    for theme, palette in palettes.items():
        missing = base - set(palette)
        assert not missing, (
            f"{theme} does not declare {sorted(missing)}, so those names fall "
            f"through to `:root` ({default}) and this theme renders another theme's "
            f"colours for them"
        )
        assert set(palette) <= base, (
            f"{theme} declares {sorted(set(palette) - base)}, which {default} "
            f"does not, so every other theme leaves them unset")


def test_each_theme_is_visibly_distinct_from_the_others():
    """A THEME CAN BE WIRED PERFECTLY AND STILL SAY NOTHING, which every other
    check here is blind to.

    A theme can declare every name, pass every contrast check and leak no
    literal while sitting within rounding of another theme's colours, so that
    clicking the chip seems to do nothing. It can also move its ground and leave alone the
    places a reader looks first, the mark's plate (`--logo*`) and the currency
    pill (`--accentlit*`), which then stay brown on a blue-black page.

    So distinctness is a measured property. The threshold is per-channel
    distance rather than a perceptual metric on purpose: it is crude, it needs no
    colour-science dependency, and it is enough to separate "a different palette"
    from "the same palette with rounding on it".

    KEY NAMES, not just an average, because a theme could shift its ground and
    leave every control alone. The ones checked here are the ones a reader
    identifies a theme by.

    The landmarks are compared between every two themes, since two themes can
    share a cast while both stand apart from Leather. The palette as a whole is
    measured against Leather's only: Admiralty and Ledger share their neutrals.
    """
    palettes, default = themes(), default_theme()

    def apart(a: str, b: str) -> int:
        return max(abs(int(a[i : i + 2], 16) - int(b[i : i + 2], 16))
                   for i in (1, 3, 5))

    def channel_order(colour: str) -> tuple[int, ...]:
        """Which channel dominates, as a rank. This is the HUE question.

        Absolute distance is the wrong test for a near-black ground: every --bg
        here sits within a few points of zero, so Leather's brown `#0a0806` and
        Admiralty's blue `#060910` are 10/255 apart while being obviously
        different colours. What separates them is WHICH channel leads, red for
        the brown and blue for the slate. Measured on the ordering, so a dark surface
        is judged by its cast rather than by a distance it cannot reach.
        """
        chans = [int(colour[i : i + 2], 16) for i in (1, 3, 5)]
        return tuple(sorted(range(3), key=lambda i: -chans[i]))

    def spread(colour: str) -> int:
        """How far the leading channel sits above the trailing one.

        The saturation question, needed because DISTANCE ALONE IS NOT ENOUGH. A
        brighter brown sits far from a darker one per channel and still reads as
        brown, so a landmark must differ in hue or in saturation, not merely in
        brightness.
        """
        chans = [int(colour[i : i + 2], 16) for i in (1, 3, 5)]
        return max(chans) - min(chans)

    # The landmarks a reader identifies a theme by. Each must differ in CAST
    # (which channel leads) or in how saturated it is. `--logo1` is the plate
    # behind the mark, `--accentlit1` the currency pill, `--chartline` the one
    # line the eye follows on the Performance card.
    landmarks = ("logo1", "accentlit1", "accent", "chartline",
                 "bg", "panel", "panel2")
    for (other, base), (theme, palette) in itertools.combinations(palettes.items(), 2):
        for name in landmarks:
            mine, theirs = palette[name], base[name]
            recast = channel_order(mine) != channel_order(theirs)
            resaturated = abs(spread(mine) - spread(theirs)) > 24
            assert recast or resaturated, (
                f"{theme}: --{name} ({mine}) has the same colour cast as "
                f"{other}'s {theirs} and a similar saturation, so it reads as the "
                f"same colour at a different brightness. This is a landmark a "
                f"reader identifies the theme by, and distance alone is not enough"
            )
    # And the palette as a whole has to move from Leather's, not only the landmarks.
    base = palettes[default]
    for theme, palette in palettes.items():
        if theme == default:
            continue
        shared = [n for n in palette if n in base and base[n][0] == palette[n][0] == "#"]
        moved = sum(1 for n in shared if apart(base[n], palette[n]) > 24)
        assert moved >= len(shared) // 3, (
            f"{theme}: only {moved} of {len(shared)} colours differ from "
            f"{default} by more than 24/255 -- this reads as {default} with noise on "
            f"it rather than as a separate theme"
        )


def test_no_colour_literal_lives_outside_a_theme_block():
    """The whole theme mechanism is "every colour is a variable". A colour
    literal in a rule survives a theme swap unchanged and leaves one palette's
    chrome on another's ground, and an `rgba(255,255,255,...)` wash is not a
    neutral hairline but a dark-theme assumption with no name.
    """
    # Everything except the theme blocks themselves, and the washes' fallback, which
    # test_each_wash_is_its_hue_and_its_fallback_draws_the_same holds to the themes.
    strays = [literal for rule in rules() if not theme_ids(rule) and "color-mix" not in rule.at
              for value in rule.decls.values()
              for literal in re.findall(r"#[0-9a-fA-F]{3,8}\b|rgba?\([0-9.,\s]*\)", value)]
    assert not strays, (
        f"colour literals outside the theme blocks: {sorted(set(strays))} -- each "
        f"one survives a theme swap unchanged. Give it a name in every theme "
        f"block and use var()."
    )


def _themed(value: str, theme: str) -> bool:
    """Whether `value` is, through its chain of var()s, a colour `theme` names."""
    while named := re.fullmatch(r"var\(--([\w-]+)\)", value.strip()):
        if named[1] in themes()[theme]:
            return True
        value = token(named[1])
    return False


def test_the_held_marker_colour_is_one_every_theme_names():
    """The held marker is what `Watch.held` is on the wire for.

    The marker drawn on a held row, and its meaning in the button's title, run in
    tests/frontend/watch-view.test.mjs. What stays here is the third way it fails,
    untheming: a colour no theme names is Leather's brass worn on Admiralty and
    Ledger, and no colour at all is the body's.
    """
    held = decls(".whold").get("color", "")
    assert all(_themed(held, theme) for theme in themes()), (
        f"the held marker's colour {held!r} is not one every theme names")


def test_the_gradient_stops_and_the_knob_take_a_colour_every_theme_names():
    """A presentation attribute cannot hold a `var()`, so a colour in one is a colour
    no theme can repaint, and the stylesheet check cannot see an attribute. A
    chart whose dot halo is Leather's own background in an attribute rings its
    dots on Admiralty in a brown the page no longer contains.

    So the meter's gradient stops carry CLASSES, which tests/frontend/watch-view.test.mjs
    reads off the drawn meter, and each class's colour in app.css is one every
    theme names.
    """
    for name in ("lo", "mid", "hi"):
        stop = decls(f".wmeter stop.{name}").get("stop-color", "")
        assert all(_themed(stop, theme) for theme in themes()), (
            f"the {name} stop's colour {stop!r} is not one every theme names")
    # The knob likewise: it takes the page's own sign palette through currentColor
    # rather than naming a colour of its own.
    assert decls(".wmknob").get("fill") == "currentColor"


#: The properties the measurement scale owns. Each is a decision about SIZE or
#: SPACE, which is exactly the class of decision that wants a shared vocabulary.
#: A border width (hairlines are 1px, always), a box-shadow offset (optical, per
#: surface), a width/height (content-driven) and a media-query breakpoint (a device
#: fact) are not, and keep their literals on purpose.
MEASURED_PROPERTIES = (
    "font-size", "border-radius", "gap", "row-gap", "column-gap",
    "padding", "padding-top", "padding-right", "padding-bottom", "padding-left",
    "margin", "margin-top", "margin-right", "margin-bottom", "margin-left",
    "font-weight", "letter-spacing",
)


def test_no_measurement_literal_lives_outside_the_token_block():
    """THE COLOUR RULE ABOVE, APPLIED TO SIZE AND SPACE.

    Every colour on this page is a named token with a test forbidding a literal,
    and measurement is held the same way. Sizes tuned one element at a time land
    within half a pixel of each other (9.5, 10.5, 11.5, 12.5), which is the
    signature of values that were never asked to agree.

    That is a visual defect and not a tidiness one. A reader perceives rhythm from
    REPETITION, so a page on which no two elements share a measurement offers none
    to perceive: every box is individually defensible and the set reads as
    assembled rather than designed.

    No allowlist, deliberately. The check is absolute, and an absolute check is
    the only kind that survives contact with a hurry. A `padding:1px` becomes
    `--s0` (2px), a difference no reader can see, in exchange for a rule with no
    exceptions in it.
    """
    # The token block is where the literals are SUPPOSED to be, and it declares
    # custom properties only, none of them one of these names. A `@font-face`'s
    # weight is the range its file covers, not a size on the page.
    strays = []
    for rule in rules():
        if rule.at.endswith("@font-face"):
            continue
        for prop, value in rule.decls.items():
            # A bare unit-ed number, or a raw font-weight keyword number.
            if prop in MEASURED_PROPERTIES and (
                re.search(r"(?<![\w.-])(?:\d+(?:\.\d+)?|\.\d+)(px|em|rem)(?![\w-])", value)
                or (prop == "font-weight" and re.fullmatch(r"\d{3}", value))
            ):
                strays.append(f"{prop}:{value}")
    assert not strays, (
        f"measurement literals outside the token block: {sorted(set(strays))} -- "
        f"each one is a size nothing else on the page shares. Pick the step it "
        f"belongs to (--t*, --s*, --r*, --w-*, --tr-*) and use var()."
    )


def test_every_rule_that_sets_the_figure_face_sets_tabular_figures():
    """MONOSPACE GAVE COLUMN ALIGNMENT FOR FREE. `--fig` does not.

    `--fig` is the proportional UI sans, where a `1` is 12.25px against a `0` at
    16.63px, so a column of figures goes ragged unless the rule also says
    `font-variant-numeric:tabular-nums`. Punctuation stays narrow, which is why
    figures do not wear the code face (see `--fig` in app.css).
    """
    faced = {",".join(rule.selectors): rule.decls for rule in rules()
             if "var(--fig)" in rule.decls.get("font-family", "")}
    assert faced, "no rule sets the figure face"
    ragged = [one for one, declared in faced.items()
              if declared.get("font-variant-numeric") != "tabular-nums"]
    assert not ragged, f"the figure face without tabular figures goes ragged: {ragged}"


def test_the_two_faces_are_declared_once_and_mean_different_things():
    """Both faces sit in the token block beside the type scale, declared once. A
    typeface is not part of a palette. Every theme would carry the identical stack,
    so a palette swap changes nothing about it, and adding a face would mean
    editing every theme block or forgetting to.

    The two must also stay DISTINCT. Collapsing them is the tidy-up that undoes the
    whole distinction: `--fig` measures, `--mono` quotes, and if they resolve to the
    same stack then an order id and a price look identical again and nothing on the
    page says which is which.
    """
    for name in ("--mono", "--fig"):
        declared = [rule for rule in rules() if name in rule.decls]
        assert len(declared) == 1 and not theme_ids(declared[0]), (
            f"{name} is declared {len(declared)} times; both faces belong in "
            f"the token block once, not in the theme blocks -- a typeface is "
            f"not part of a palette"
        )
    mono, fig = token("mono"), token("ui")
    assert "monospace" in mono, (
        "--mono is no longer a monospace stack, so the identifiers it dresses "
        "(order ids, tickers, paths) have lost the fixed cell that makes them "
        "scannable character by character"
    )
    assert "monospace" not in fig, (
        "--fig resolves to a monospace stack, which reintroduces the defect it "
        "exists to fix: a monospace comma is a full digit wide, so it punches a "
        "hole in every thousands-separated figure on the page"
    )


@pytest.mark.parametrize("width", [1320, 760])
def test_the_period_row_does_not_depend_on_has(width):
    """The period's own row is the plain `.brand` rule, and `:has(.period:empty)`
    takes it away. A row granted by `.brand:has(.period:not(:empty))` is dropped by
    a browser without `:has()` (Firefox before 121), which then keeps the one-row
    header on the tabs that have a period and runs it past the window. This way
    such a browser pays only a dead strip on the tabs with no period.
    """
    at = f"@media(max-width:{width}px)"
    areas = decls(".brand", at).get("grid-template-areas", "").replace('"', "")
    assert "period period" in areas, (
        f"at {width}px the period row is granted by :has(), which older browsers drop")
    revert = decls(".brand:has(.period:empty)", at)
    assert "period period" not in revert.get("grid-template-areas", "").replace('"', "")
    assert "grid-template-areas" in revert
    assert "grid-template-columns" in revert and "row-gap" in revert, (
        "the revert must restate what the other width's rules would otherwise win")
    assert not decls(".brand:has(.period:not(:empty))", at)


def test_every_control_has_a_visible_keyboard_focus_ring():
    """Keyboard focus wears the page's own ring, never the browser's default,
    which is off-palette (Chrome's blue on a <select>).

    Declared once for `:focus-visible` rather than per control, so a button
    added later is reachable by default instead of by remembering.
    """
    # --accent: a palette name says a ROLE, since a theme can repaint it, and a
    # ring hardcoded to one theme's brown would be invisible against another
    # theme's ground.
    assert decls(":focus-visible").get("outline") == "2px solid var(--accent)", (
        "the global focus ring is gone, so keyboard users cannot see focus"
    )
    # :focus-visible, not :focus, or a mouse click leaves a ring that reads as a
    # stuck selection.
    assert all(decls(f"{flush}:focus-visible").get("outline-offset") == "-2px"
               for flush in (".tab", ".icobtn")), (
        "the inset offset is gone; these two sit flush to a panel edge, where "
        "an outset ring is clipped"
    )


def test_a_tooltip_is_hidden_until_hovered_or_focused():
    """The note lives in the DOM, so without the reveal rules it renders as a
    visible block on every card.
    """
    tip = decls(".tip")
    assert tip.get("visibility") == "hidden", "the tip is not hidden"
    for trigger in (".tipped:hover>.tip", ".tipped:focus>.tip",
                    ".tipped:focus-within>.tip"):
        assert decls(trigger).get("visibility") == "visible", f"no reveal on {trigger}"
    assert tip.get("position") == "absolute", (
        "a static tip would change the card's height when shown and shift the grid"
    )


def stats_divisors() -> dict[str, int]:
    """{modifier or "": the number its grid's tile count is a multiple of}, as
    format.js's `statsGrid` draws a grid for each count it does not refuse."""
    script = (f"import {{statsGrid}} from '{(STATIC / 'format.js').as_uri()}';"
              "const out={};"
              "for(let n=1;n<=24;n++){let html;try{html=statsGrid(Array(n).fill(''));}"
              "catch(e){continue;}"
              "(out[html.match(/class=\"stats ?([^\"]*)\"/)[1]]??=[]).push(n);}"
              "console.log(JSON.stringify(out));")
    drawn = json.loads(subprocess.run([node(), "--input-type=module", "-e", script],
                                      capture_output=True, text=True, encoding="utf-8",
                                      timeout=60, check=True).stdout)
    assert drawn, "statsGrid drew no grid for any count"
    return {mod: math.gcd(*counts) for mod, counts in drawn.items()}


#: The grids the scoreboard sets columns on. A query on `.stats` resets every
#: modifier, so `c3` names itself at 1180px to keep three columns, since three tiles
#: in two columns is an orphan. The half-width card's grid holds a multiple of four
#: too, as its tiles take no modifier.
STATS_GRIDS = (".stats", ".stats:where(.c3)", ":where(.duo) .stats")


def test_the_scoreboard_is_a_grid_whose_columns_every_tile_count_divides():
    """THE ARITHMETIC THAT FORBIDS A GRID, satisfied instead of dodged.

    A tile count no column count divides orphans a cell in a fixed grid, and the
    obvious edit, a flex row whose `flex:1 1 <basis>` lets the last row absorb the
    remainder, is a regression. Wrapped flex rows size INDEPENDENTLY, so five
    tiles sit above four wider ones and no column edge lines up down the panel: a
    flush right edge, bought with the interior alignment.

    So the grid's columns divide its tile count at every breakpoint, and the count
    picks the modifier: `statsGrid` gives a multiple of four no modifier and a
    multiple of three `c3`, and refuses any other, so no view names its grid and
    no table here restates a view's count. The columns are parsed out of the CSS,
    so retuning a breakpoint is free and introducing an orphan is not.
    """
    assert decls(".stats").get("display") == "grid", (
        "the scoreboard is a flex row again, so its wrapped rows will size "
        "independently and the columns will not line up"
    )
    assert not any(".stat.lead" in one for rule in rules() for one in rule.selectors), (
        "a lead tile spans the first row again, so the reader's order has "
        "nowhere to start and the header's period figure has a duplicate"
    )
    divisors = stats_divisors()
    assert divisors == {"": 4, "c3": 3}, divisors
    for grid, cols in _stats_column_counts().items():
        mod = re.search(r":where\(\.(c\d)\)", grid)[1] if ".stats:where(.c" in grid else ""
        for count in cols:
            assert divisors[mod] % count == 0, (
                f"`{grid}` holds a multiple of {divisors[mod]} tiles in {count} columns, "
                f"which leaves an empty cell -- the orphan the flex row existed to avoid")
        assert cols[-1] == 1, (
            f"`{grid}` never reaches one column, so on a phone its tiles stay "
            f"{cols[-1]} across and the figures inside them wrap")
    for view in ("dashboard-view.js", "portfolio-view.js", "zdte-view.js"):
        assert 'class="stats' not in (STATIC / view).read_text(encoding="utf-8"), (
            f"{view} names its grid's columns instead of handing statsGrid its tiles")


def _stats_column_counts() -> dict[str, tuple[int, ...]]:
    """Columns per grid at each window the grids change at, widest first, read off
    the CSS.

    A bare `repeat(n,1fr)` is n columns and `1fr` is one. Every modifier and
    context is at `.stats`' rank, so a query on `.stats` reaches it, unless the
    same query names it after, which it does to keep a count of its own.
    """
    def columns(value: str) -> int:
        found = re.fullmatch(r"repeat\((\d+),1fr\)", value)
        assert found or value == "1fr", f"a column count this reader does not know: {value}"
        return int(found.group(1)) if found else 1

    def window(rule: Rule) -> float:
        return math.inf if not rule.at else int(
            re.fullmatch(r"@media\(max-width:(\d+)px\)", rule.at)[1])

    named = {name: {window(rule): columns(rule.decls["grid-template-columns"])
                    for rule in rules() if name in rule.selectors
                    and "grid-template-columns" in rule.decls}
             for name in STATS_GRIDS}
    windows = sorted({w for by in named.values() for w in by}, reverse=True)
    counts: dict[str, tuple[int, ...]] = {}
    for name, by in named.items():
        base, shown = named[".stats"], []
        for w in windows:
            shown.append(by[w] if w in by else base.get(w, shown[-1] if shown else 0))
        counts[name] = tuple(shown)
    return counts


def test_a_browser_without_container_queries_still_shows_a_fitting_figure():
    """The day's figure leans on three things an older browser lacks: container
    queries and `:has()` (Safari and iOS before 16, Firefox before 121 for
    `:has()`) for the compact form below 72px, and the `lh` unit (Safari before
    16.4, Firefox before 120) for the one-line box the amount wraps off. Without
    them both forms would show at once and a phone's cells would clip the amount.
    The box is sized in `em` against its own line height, so the wrap-off switch
    works in any browser with flexbox, and a fallback gives the compact form a
    size a phone's cell can hold. A browser with both features skips the
    fallback, so nothing moves there.
    """
    fig = decls(".day .dpl")
    assert not any("lh" in value for value in fig.values()), (
        "the figure's one-line box is sized in lh, which older browsers drop")
    assert fig.get("line-height") == "1.5" and fig.get("height") == "1.5em"
    fallback = next((rule.at for rule in rules() if rule.at.startswith("@supports not")
                     and "container-type:inline-size" in rule.at and ":has(" in rule.at), "")
    assert fallback, "no fallback for a browser without container queries or :has()"
    compact_form = decls(".day .dpln", fallback)
    assert re.fullmatch(r"min\(var\(--t1\),[\d.]+vw\)", compact_form.get("font-size", "")) \
        and compact_form.get("min-height") == "100%", (
        "the fallback does not size the compact form to a phone's cell")


def test_a_tile_sizes_its_figure_to_its_own_width():
    """Each tile is a container, and its figure is a share of the tile's width
    between the panel-title size and the figure size, so every tile's figure fits
    whatever its length, with no count of characters in the JS. The longest the
    page prints, "−€12,345,678.90", is 8.5em wide in the figure face (0.56 to
    0.64em a character, measured in Chromium). A Dashboard tile's content is 275px
    at 1440px, where its figure stays 26px, and a browser without container
    queries draws 26px everywhere."""
    assert decls(".stat").get("container-type") == "inline-size", (
        "a tile is not its own container, so its figure sizes against something else")
    size = re.fullmatch(r"clamp\(var\(--t6\),([\d.]+)cqi,var\(--t7\)\)",
                        decls(".stat .v").get("font-size", ""))
    assert size, "a tile's figure is not a share of its tile's width between --t6 and --t7"
    share = float(size[1]) / 100
    assert share * 8.5 <= 1, "the longest figure runs past its tile"
    assert share * 275 >= float(token("t7").removesuffix("px")), (
        "a Dashboard tile at 1440px draws its figure smaller than it always has")
    fallback = next((rule.at for rule in rules() if rule.at.startswith("@supports not")
                     and "container-type:inline-size" in rule.at and ":has(" not in rule.at), "")
    assert decls(".stat .v", fallback).get("font-size") == "var(--t7)", (
        "a browser without container queries drops the clamp and the figure inherits "
        "the tile's size")


def test_no_negation_takes_a_list():
    """A `:not()` holding a selector list is Selectors 4, which Firefox before 84
    drops along with its whole rule, and the stylesheet gives it no fallback, so
    none is written (the owner's decision). Each negation takes one selector,
    chained, or inside `:where()` to add no rank."""
    lists = [one for rule in rules() for one in rule.selectors
             for arg in re.findall(r":not\(((?:[^()]|\([^()]*\))*)\)", one)
             if len(_split(arg, ",")) > 1]
    assert not lists, f"these selectors negate a list: {lists}"


def test_no_data_encoding_reads_the_chromes_accent():
    """`--accent` is the page's chrome. The replay, its legend, the event cards and
    the held marker each read a role name of their own, so tuning the chrome for a
    theme does not retune the replay's entry and exit marks."""
    data = [",".join(rule.selectors) for rule in rules()
            if any("var(--accent)" in v or "var(--accent2)" in v for v in rule.decls.values())
            and re.search(r"\.(replay|lg|evk|whold)\b", ",".join(rule.selectors))]
    assert not data, f"these data encodings read the chrome's accent: {data}"


def test_reduced_motion_stops_every_animation_and_transition_in_one_block():
    """A reader who asked for less motion gets none: the Sync spin, the caret, the
    tooltips and the event cards included, not only the sheen and the banner's
    fade. One block says so for every element, so a motion added later is covered
    by default rather than by remembering."""
    blocks = {rule.at for rule in rules() if "prefers-reduced-motion" in rule.at}
    assert len(blocks) == 1, blocks
    everything = decls("*", blocks.pop())
    assert everything == {"animation-duration": "1ms!important",
                          "animation-iteration-count": "1!important",
                          "transition": "none!important"}, everything


def test_keyboard_focus_is_one_ring_nothing_hides_or_borrows():
    """Focus is drawn by `:focus-visible` alone. No control draws a ring of its own
    over it, none removes it, and no selection borrows the outline, which would hide
    the ring on the selected calendar day."""
    ring = {"outline", "outline-style", "outline-width", "outline-color"}
    outlined = sorted(one for rule in rules() for one in rule.selectors if ring & set(rule.decls))
    assert outlined == [":focus-visible"], outlined


def test_the_tab_icon_wears_leathers_logo_edge_and_mark():
    """A favicon renders outside the page, where the custom properties do not
    reach, so `mark.svg` spells Leather's colours itself: the field's gradient is
    the logo's, its edge the accent's edge, and the star's two faces the mark's."""
    import xml.etree.ElementTree as ET

    svg = ET.parse(STATIC / "mark.svg").getroot()
    ns = "{http://www.w3.org/2000/svg}"
    leather = {name: value.lower() for name, value in themes()["leather"].items()}
    assert [stop.get("stop-color") for stop in svg.iter(f"{ns}stop")] == [
        leather["logo1"], leather["logo2"], leather["logo3"]]
    assert {rect.get("stroke") for rect in svg.iter(f"{ns}rect")} - {None} == {
        leather["accentedge"]}
    assert {path.get("fill") for path in svg.iter(f"{ns}path")} == {
        leather["markhi"], leather["marklo"]}
