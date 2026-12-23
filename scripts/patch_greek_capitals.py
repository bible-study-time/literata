#!/usr/bin/env python3
"""Gives the Greek capitals with marks a width that covers their marks.

Literata draws the breathing or accent of a Greek capital (Ἰ, Ἔ, Ώ) left of
the letter's box, over the space before the word: "εἰς Ἱεροσόλυμα" reads
like one word. This moves such a letter right, marks and all, until its
marks start CLEARANCE units inside the box, and widens its advance by as
much. The marks of a heavy letter reach further out than a light one's, so
the shift varies with the weight and the optical size, as the drawing does.
Nothing is redrawn.

    python3 scripts/patch_greek_capitals.py FONT.ttf ...           patch in place
    python3 scripts/patch_greek_capitals.py --check OLD.ttf NEW.ttf

A patched font has nothing left to move: running it again changes nothing.
Needs fontTools.
"""
import argparse
import itertools
import math
import unicodedata

from fontTools.pens.boundsPen import BoundsPen
from fontTools.pens.recordingPen import DecomposingRecordingPen
from fontTools.ttLib import TTFont
from fontTools.ttLib.tables.TupleVariation import TupleVariation
from fontTools.varLib.builder import buildVarData, buildVarIdxMap, buildVarRegion
from fontTools.varLib.models import VariationModel, normalizeLocation

CLEARANCE = 20
# The marks drawn before a capital: varia, oxia, the breathings, perispomeni.
BESIDE = set("\u0300\u0301\u0313\u0314\u0342")
USE_MY_METRICS = 0x200
NOTE = "; Greek capitals respaced"


def greek_capitals(font):
    """The Greek capitals with a breathing or accent, and their alternates
    (.ss01), by glyph name. Not the plain letters, nor those with a mark
    centred above (Ϊ, Ᾱ): a serif may stand a little outside its box."""
    names = {
        name
        for code, name in font.getBestCmap().items()
        if (0x370 <= code <= 0x3FF or 0x1F00 <= code <= 0x1FFF)
        and unicodedata.category(chr(code)) in ("Lu", "Lt")
        and set(unicodedata.normalize("NFD", chr(code))) & BESIDE
    }
    return [n for n in font.getGlyphOrder() if n in names or (n.endswith(".ss01") and n[:-5] in names)]


def locations(font):
    """The lowest, default and highest value of every axis, combined."""
    if "fvar" not in font:
        return [{}]
    axes = font["fvar"].axes
    values = [sorted({a.minValue, a.defaultValue, a.maxValue}) for a in axes]
    return [dict(zip([a.axisTag for a in axes], v)) for v in itertools.product(*values)]


def left_edges(font, names, at):
    """Each glyph's leftmost point at each location of `at`."""
    edges = {n: [] for n in names}
    for location in at:
        glyphs = font.getGlyphSet(location=location)
        for n in names:
            pen = BoundsPen(glyphs)
            glyphs[n].draw(pen)
            edges[n].append(pen.bounds[0])
    return edges


def shifts(font):
    """The glyphs to move, each with its shift at every location."""
    return {
        n: [max(0, CLEARANCE - math.floor(x)) for x in edges]
        for n, edges in left_edges(font, greek_capitals(font), locations(font)).items()
        if min(edges) < 0
    }


def subtables(font, tag, kind):
    for lookup in font[tag].table.LookupList.Lookup:
        for sub in lookup.SubTable:
            sub = getattr(sub, "ExtSubTable", sub)
            if sub.LookupType == kind:
                yield sub


def vary(variations, model, by_location, components):
    """Adds the part of the shift that depends on the location: to every
    component's offset, and to the advance (the second phantom point)."""
    for delta, support in list(zip(model.getDeltas(by_location), model.supports))[1:]:
        delta = round(delta)
        if not delta:
            continue
        variation = next((v for v in variations if v.axes == support), None)
        if not variation:
            variation = TupleVariation(support, [(0, 0)] * (components + 4))
            variations.append(variation)
        for i in [*range(components), components + 1]:
            x, y = variation.coordinates[i] or (0, 0)
            variation.coordinates[i] = (x + delta, y)


def widen(font, todo, model):
    """Adds the varying part of the shift to the moved glyphs' advances in
    HVAR, as rows of their own; every other glyph keeps its row (rebuilding
    the table from the outlines would change some)."""
    order = font.getGlyphOrder()
    hvar = font["HVAR"].table
    store = hvar.VarStore
    regions = [r.get_support(font["fvar"].axes) for r in store.VarRegionList.Region]
    index = dict(hvar.AdvWidthMap.mapping) if hvar.AdvWidthMap else {n: i for i, n in enumerate(order)}
    supports = model.supports[1:]
    for support in supports:
        if support not in regions:
            regions.append(support)
            store.VarRegionList.Region.append(buildVarRegion(support, [a.axisTag for a in font["fvar"].axes]))
    store.VarRegionList.RegionCount = len(regions)
    columns = sorted({regions.index(s) for s in supports} | {i for d in store.VarData for i in d.VarRegionIndex})
    rows = []
    for name, by_location in todo.items():
        data = store.VarData[index[name] >> 16]
        row = dict(zip(data.VarRegionIndex, data.Item[index[name] & 0xFFFF]))
        for support, delta in zip(supports, model.getDeltas(by_location)[1:]):
            region = regions.index(support)
            row[region] = row.get(region, 0) + round(delta)
        index[name] = (len(store.VarData) << 16) + len(rows)
        rows.append([row.get(i, 0) for i in columns])
    store.VarData.append(buildVarData(columns, rows, optimize=False))
    store.VarDataCount = len(store.VarData)
    hvar.AdvWidthMap = buildVarIdxMap([index[n] for n in order], order)


def patch(path):
    font = TTFont(path)
    glyf, hmtx = font["glyf"], font["hmtx"]
    todo = shifts(font)
    if not todo:
        print(f"{path}: nothing to move")
        return
    for name in font.getGlyphOrder():
        glyph = glyf[name]
        if glyph.isComposite():
            for c in glyph.components:
                if c.glyphName in todo:
                    raise SystemExit(f"{name} is built from {c.glyphName}, which moves: not handled")
    at = locations(font)
    default = 0
    if "fvar" in font:
        axes = font["fvar"].axes
        limits = {a.axisTag: (a.minValue, a.defaultValue, a.maxValue) for a in axes}
        # An axis at its default is left out: the default location is {}.
        normal = [{t: v for t, v in normalizeLocation(l, limits).items() if v} for l in at]
        model = VariationModel(normal, [a.axisTag for a in axes])
        default = normal.index({})
    for name, by_location in todo.items():
        dx = by_location[default]
        if "gvar" in font:
            vary(font["gvar"].variations[name], model, by_location, len(glyf[name].components))
        glyph = glyf[name]
        if not glyph.isComposite():
            raise SystemExit(f"{name} is not built from parts: not handled")
        for c in glyph.components:
            c.x += dx
            # The plain capital's width no longer holds for this one.
            c.flags &= ~USE_MY_METRICS
        glyph.recalcBounds(glyf)
        advance, _ = hmtx[name]
        hmtx[name] = (advance + dx, glyph.xMin)
    for sub in subtables(font, "GPOS", 4):
        for name, record in zip(sub.BaseCoverage.glyphs, sub.BaseArray.BaseRecord):
            for anchor in record.BaseAnchor:
                if name in todo and anchor:
                    anchor.XCoordinate += todo[name][default]
    if "HVAR" in font:
        widen(font, todo, model)
    for record in font["name"].names:
        if record.nameID == 5:
            record.string = record.toUnicode() + NOTE
    font.save(path)
    print(f"{path}: {len(todo)} capitals moved by {min(map(min, todo.values()))} to {max(map(max, todo.values()))} units")


def outline(glyphs, name):
    pen = DecomposingRecordingPen(glyphs)
    glyphs[name].draw(pen)
    return [op for op, _ in pen.value], [p for _, points in pen.value for p in points]


def check(old_path, new_path):
    """At every location: the moved capitals fit their box and are otherwise
    the same drawing; every other glyph is as it was. To the unit: a font's
    deltas are whole numbers."""
    old, new = TTFont(old_path), TTFont(new_path)
    moved = shifts(old)
    problems = []
    if old.getGlyphOrder() != new.getGlyphOrder():
        problems.append("the glyphs differ")
    at = locations(old)
    between = [{t: (a[t] + b[t]) / 2 for t in a} for a, b in itertools.combinations(at, 2)]
    for n, edges in left_edges(new, greek_capitals(new), at + between).items():
        if min(edges) < 0:
            problems.append(f"{n}: still left of its box by {-min(edges)}")
        elif n in moved and max(edges) > 3 * CLEARANCE:
            problems.append(f"{n}: a gap of {max(edges)} before its marks")
    for i, location in enumerate(at):
        a, b = old.getGlyphSet(location=location), new.getGlyphSet(location=location)
        for name in old.getGlyphOrder():
            dx = moved[name][i] if name in moved else 0
            slack = 2.5 if name in moved else 0.01
            if abs(b[name].width - a[name].width - dx) > slack:
                problems.append(f"{name} at {location}: width {a[name].width} became {b[name].width}")
            (ops, before), (new_ops, after) = outline(a, name), outline(b, name)
            if ops != new_ops or any(abs(q[0] - p[0] - dx) > slack or abs(q[1] - p[1]) > 0.01 for p, q in zip(before, after)):
                problems.append(f"{name} at {location}: drawn differently")
    for tag in sorted(set(old.keys()) | set(new.keys())):
        if tag in ("GlyphOrder", "head", "hmtx", "hhea", "glyf", "gvar", "HVAR", "loca", "name", "GPOS"):
            continue
        if tag not in new or tag not in old or old.getTableData(tag) != new.getTableData(tag):
            problems.append(f"table {tag} differs")
    print("\n".join(problems[:40]) or f"{new_path}: {len(moved)} capitals moved, all else unchanged")
    return 1 if problems else 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--check", action="store_true", help="compare OLD.ttf and NEW.ttf")
    ap.add_argument("fonts", nargs="+")
    args = ap.parse_args()
    if args.check:
        raise SystemExit(check(*args.fonts))
    for font_path in args.fonts:
        patch(font_path)
