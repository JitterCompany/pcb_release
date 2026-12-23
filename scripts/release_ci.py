#!/usr/bin/env python3
"""Config-driven PCB release  (generic — destined for common/kicad_pcb_release; no project specifics).

Inverts the old interactive release_pcb.py: `release.toml` declares INTENT +
requirements + stackup strictness; CI GENERATES the matching manufacturing
outputs, then EXTRACTS facts from the structured exports (never regexes the
board file, except the small via-tenting block that no export carries), RESOLVES
them against the config, and emits:

  * release_spec.toml            -- committed, drift-checked (like pinmap.toml).
                                    Each value carries a terse provenance comment.
  * production/README-manufacturing.txt  -- the fab-spec checklist.

Modes:
  --build   generate outputs into production/, emit spec + README, run checks.
  --drift   regenerate spec to a temp dir and diff vs the committed one (CI).
  --check   run the release checks only.

Fab-spec sources: gerber job file (.gbrjob JSON) for size/thickness/layers/
finish/impedance/material-stackup/soldermask-colour; pick&place CSVs for the
SMD/THT x side counts; the .kicad_pcb (setup) block for via tenting; and (reusing
Kicad_bom_sync's netlist_reader) the BOM ref set for the pick&place >= BOM check.
"""
import argparse
import atexit
import csv
import datetime
import difflib
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import kicad_netlist as K

# ----------------------------- tiny TOML reader (no deps; py3.8+) -----------------------------
def _val(v):
    v = v.strip()
    if v.startswith("[") and v.endswith("]"):
        inner = v[1:-1].strip()
        return [_val(x) for x in inner.split(",")] if inner else []
    if len(v) >= 2 and v[0] in "\"'" and v[-1] == v[0]:
        return v[1:-1]
    if v in ("true", "false"):
        return v == "true"
    try:
        return int(v)
    except ValueError:
        try:
            return float(v)
        except ValueError:
            return v

def load_toml(path):
    """Parse the small subset we use: [section], key = string|bool|int|[strings].
    Keys before any [section] land at the root, so a small single-purpose config
    (e.g. pinmap.config.toml) needn't invent a section just to hold three keys."""
    root = {}
    cur = root
    for raw in open(path):
        line = raw.split("#", 1)[0].strip()          # (no '#' inside our string values)
        if not line:
            continue
        if line.startswith("[") and line.endswith("]"):
            cur = root.setdefault(line[1:-1].strip(), {})
        elif "=" in line:
            k, v = line.split("=", 1)
            cur[k.strip()] = _val(v)
    return root

def validate_config(cfg):
    """Fail fast on invalid / contradictory config, before any export."""
    su = cfg.get("stackup", {})
    spec = su.get("spec", "standard")
    if spec not in ("standard", "impedance", "controlled"):
        print(f"::error::[release] [stackup] spec must be standard|impedance|controlled, got '{spec}'")
        sys.exit(1)
    if spec == "standard" and str(su.get("impedance_note", "")).strip():
        print("::error::[release] [stackup] spec='standard' but impedance_note is set -- "
              "use spec='impedance' (or clear impedance_note)")
        sys.exit(1)

# ----------------------------- kicad-cli helpers -----------------------------
# kicad-cli is chatty on success, so we capture rather than stream -- but we must
# never DISCARD it: an unresolvable 3D model is reported on stdout with exit 0,
# and a failing export used to leave us with no diagnostics at all.
# kicad-cli has three separate wordings for "this part won't be in the output":
# the path didn't resolve, the file isn't there, or the file is there but is not
# readable / not a model it can parse. All three mean a hollow deliverable.
MODEL_FAIL = re.compile(r"Could not add 3D model for \S+|"
                        r"^File not found:|"
                        r"^Cannot identify actual file type for|"
                        r"^No model for filename")

def cli(*args, env=None):
    """Run kicad-cli -> combined stdout+stderr. Raises on non-zero, printing the
    captured output first so CI shows WHY the export failed."""
    p = subprocess.run(["kicad-cli", *args], capture_output=True, text=True, env=env)
    out = (p.stdout or "") + (p.stderr or "")
    if p.returncode != 0:
        print(f"::error::[release] kicad-cli {' '.join(args[:3])} failed (exit {p.returncode})")
        for line in out.splitlines():
            print(f"    | {line}")
        raise subprocess.CalledProcessError(p.returncode, ["kicad-cli", *args], out)
    return out

def model_failures(out):
    """-> [str] kicad-cli's own complaints about 3D models it could not load.
    The 3d-lint gate should have caught these already; this is the backstop that
    also covers whatever the linter's own path resolution gets wrong."""
    return [l.strip() for l in out.splitlines() if MODEL_FAIL.match(l.strip())]

def generate_pos(pcb, outdir):
    """Just the pick&place CSVs (all placed + SMD-only), DNP excluded -- light,
    no gerbers, for the early pos>=BOM check."""
    os.makedirs(outdir, exist_ok=True)
    cli("pcb", "export", "pos", "--format", "csv", "--units", "mm", "--side", "both",
        "--exclude-dnp", "-o", outdir + "/all-pos.csv", pcb)
    cli("pcb", "export", "pos", "--format", "csv", "--units", "mm", "--side", "both",
        "--exclude-dnp", "--smd-only", "-o", outdir + "/smd-pos.csv", pcb)

def generate_gerbers(pcb, outdir, layers):
    """Export ONLY the required gerber layers (+ drill). An explicit --layers list
    avoids kicad-cli's default dump of adhesive/courtyard/user/margin layers no fab
    needs -- matching what the manual process would hand-export.

    kicad-cli SILENTLY IGNORES an unknown/disabled layer name, so we count the
    gerbers actually produced and fail if it doesn't equal the layers requested --
    a missing fab layer must never slip through."""
    os.makedirs(outdir, exist_ok=True)
    before = set(os.listdir(outdir))
    cli("pcb", "export", "gerbers", "--layers", ",".join(layers), "-o", outdir + "/", pcb)
    produced = [f for f in os.listdir(outdir) if f not in before and not f.endswith(".gbrjob")]
    if len(produced) != len(layers):
        print(f"::error::[release] exported {len(produced)} gerbers but requested {len(layers)} "
              f"layers ({', '.join(layers)}) -- a layer was rejected/silently dropped by kicad-cli")
        sys.exit(1)
    cli("pcb", "export", "drill", "--excellon-separate-th", "-o", outdir + "/", pcb)

def board_layers(pcb):
    """Parse the board's enabled layers -> (copper_canonical_in_order, resolve),
    where resolve(name) maps a friendly layer name (canonical OR user name; '.'/'_'
    and case-insensitive, gerber extension tolerated) to its canonical --layers
    token, or None."""
    # Close on ANY indentation: KiCad 7+ writes tabs, KiCad 6 writes spaces. The
    # old r"\n\t\)" matched only tab-indented files, so a KiCad 6 board crashed here
    # with a bare AttributeError on m.group(1).
    m = re.search(r"\(layers\s*(.*?)\n[ \t]*\)", open(pcb).read(), re.S)
    if not m:
        sys.exit(f"release: cannot find the (layers ...) block in {pcb} -- unsupported "
                 f"board format?")
    canon2user = {}
    for lm in re.finditer(r'\(\d+ "([^"]+)" \w+(?:\s+"([^"]+)")?\)', m.group(1)):
        canon2user[lm.group(1)] = lm.group(2) or lm.group(1)
    def cu_key(c):
        if c == "F.Cu": return -1
        if c == "B.Cu": return 1 << 30
        mm = re.match(r"In(\d+)\.Cu", c); return int(mm.group(1)) if mm else 1 << 20
    copper = sorted([c for c in canon2user if c.endswith(".Cu")], key=cu_key)
    norm = lambda s: re.sub(r"[^a-z0-9]", "", re.sub(r"\.(gbr|gm\d|g[a-z][a-z0-9]*)$", "", s.lower()))
    lut = {}
    for canon, usr in canon2user.items():
        lut.setdefault(norm(canon), canon); lut.setdefault(norm(usr), canon)
    return copper, (lambda name: lut.get(norm(name)))

def required_layers(cfg, resolve, copper, asm_sides, stencil_sides):
    """The layers a fab actually needs, from the config (like the manual script's
    categories): all copper + both mask/silk + Edge.Cuts, paste per STENCIL side,
    fab per ASSEMBLY side, plus configured special layers. Unknown special layers
    warn (never silently drop)."""
    L = list(copper) + ["F.Mask", "B.Mask", "F.SilkS", "B.SilkS", "Edge.Cuts"]
    if "top" in stencil_sides: L.append("F.Paste")
    if "bottom" in stencil_sides: L.append("B.Paste")
    if "top" in asm_sides: L.append("F.Fab")
    if "bottom" in asm_sides: L.append("B.Fab")
    for name in cfg.get("fab", {}).get("special_layers", []):
        tok = resolve(name)
        if not tok:
            print(f"::error::[release] special layer '{name}' (release.toml [fab]) is not on the board")
            sys.exit(1)
        L.append(tok)
    # if the stackup spec involves impedance, auto-add the board's marked impedance
    # gerber -- a user layer named ~"Impedance" (list it in special_layers instead
    # if yours has a different name).
    if cfg.get("stackup", {}).get("spec", "standard") in ("impedance", "controlled"):
        imp_layer = resolve("Impedance")
        if imp_layer:
            L.append(imp_layer)
    return list(dict.fromkeys(L))    # dedup, preserve order (impedance layer may repeat a special layer)

_PASSIVE_METRIC = re.compile(r"(^.*\s+[0-9]+)\s+[0-9]+[Mm]etric$")
def translate_fp(fp):
    """Footprint -> readable form (same rules as Kicad_bom_sync/translate_fp): drop
    the library prefix, '_' -> space, drop the metric-size suffix on passives.
    E.g. 'Capacitor_SMD:C_0603_1608Metric' -> 'C 0603'."""
    if not fp:
        return ""
    fp = str(fp).partition(":")[2] or str(fp)
    fp = fp.replace("_", " ").strip()
    m = _PASSIVE_METRIC.match(fp)
    return m.group(1) if m else fp

def _translate_bom_footprints(csv_path):
    """Rewrite the Footprint column of a kicad-cli BOM CSV to the readable form."""
    with open(csv_path, newline="") as f:
        rows = list(csv.reader(f))
    if not rows:
        return
    hdr = [h.strip().lower() for h in rows[0]]
    if "footprint" not in hdr:
        return
    fi = hdr.index("footprint")
    for r in rows[1:]:
        if len(r) > fi:
            r[fi] = translate_fp(r[fi])
    with open(csv_path, "w", newline="") as f:
        csv.writer(f).writerows(rows)

def parse_alt(text):
    """Symbol field `alt` -> [(mpn, note)]. Commas inside a note's parentheses
    belong to the note, so split only at depth 0.

    >>> parse_alt("SN74LVC1G123DCUR (TI, same footprint)")
    [('SN74LVC1G123DCUR', 'TI, same footprint')]
    >>> parse_alt("A1, B2 (tube vs reel),C3")
    [('A1', ''), ('B2', 'tube vs reel'), ('C3', '')]
    >>> parse_alt("  ")
    []
    """
    items, depth, cur = [], 0, ""
    for ch in text or "":
        depth += (ch == "(") - (ch == ")")
        if ch == "," and depth <= 0:
            items.append(cur)
            cur = ""
        else:
            cur += ch
    items.append(cur)
    out = []
    for item in items:
        m = re.match(r"\s*([^(]*?)\s*(?:\((.*)\))?\s*$", item, re.S)
        mpn, note = (m.group(1), (m.group(2) or "").strip()) if m else (item.strip(), "")
        if mpn or note:
            out.append((mpn, note))
    return out

def _expand_refs(cell):
    """'C1,C3-C5' -> ['C1', 'C3', 'C4', 'C5'], undoing kicad-cli's ref ranges."""
    refs = []
    for part in filter(None, (p.strip() for p in cell.split(","))):
        m = re.fullmatch(r"([A-Za-z_#]+)(\d+)-\1(\d+)", part)
        if m:
            refs += [f"{m.group(1)}{n}" for n in range(int(m.group(2)), int(m.group(3)) + 1)]
        else:
            refs.append(part)
    return refs

# Part fields that must agree within a BOM group. A disagreement is almost always
# a copied symbol whose fields were only half updated.
PART_FIELDS = ("Manufacturer", "MPN", "Farnell", "Mouser", "Digikey")

def merge_field(values):
    """Group cell from the parts' values: the one non-empty value, '' if none,
    None when non-empty values differ.

    >>> merge_field(["X1", "", " X1 "])
    'X1'
    >>> merge_field(["", ""])
    ''
    >>> merge_field(["X1", "X2", ""]) is None
    True
    """
    distinct = {v.strip() for v in values} - {""}
    if len(distinct) > 1:
        return None
    return distinct.pop() if distinct else ""

def field_conflict(group, field, values):
    """The error for one field that differs within a group, with the fix. The
    refs that differ from the most common value are named, as they are the
    likely half-updated copies.

    >>> field_conflict("R1-R3", "MPN", {"R1": "A", "R2": "A", "R3": "B"})
    'R1-R3: grouped parts have different MPN values (R1=A; R2=A; R3=B). Make them agree, or give R3 its own Value. A second source belongs in the alt field.'
    """
    detail = "; ".join(f"{ref}={v or '(none)'}" for ref, v in values.items())
    counts = {}
    for v in values.values():
        if v.strip():
            counts[v.strip()] = counts.get(v.strip(), 0) + 1
    common = max(counts, key=lambda v: (counts[v], v))
    odd = [ref for ref, v in values.items() if v.strip() and v.strip() != common]
    who = ", ".join(odd)
    return (f"{group}: grouped parts have different {field} values ({detail}). "
            f"Make them agree, or give {who} {'its' if len(odd) == 1 else 'their'} own Value. "
            f"A second source belongs in the alt field.")

def _fields_by_ref(sch):
    """-> {ref: {field: value}}, read ungrouped: a grouped export comma-joins
    differing values and drops empty ones, so a conflict looks like a list.
    kicad-cli matches field names case-sensitively, hence three spellings of alt."""
    alt_names = ("alt", "Alt", "ALT")
    names = alt_names + PART_FIELDS
    fd, tmp = tempfile.mkstemp(suffix=".csv")
    os.close(fd)
    try:
        cli("sch", "export", "bom", "--exclude-dnp", "--fields", ",".join(("Reference",) + names),
            "--ref-range-delimiter", "", "-o", tmp, sch)
        with open(tmp, newline="") as f:
            rows = list(csv.reader(f))[1:]
    finally:
        os.remove(tmp)
    out = {}
    for r in rows:
        if not r:
            continue
        vals = dict(zip(names, (v.strip() for v in r[1:])))
        d = {f: vals.get(f, "") for f in PART_FIELDS}
        d["alt"] = next((vals[n] for n in alt_names if vals.get(n)), "")
        out[r[0]] = d
    return out

def _alt_cells(group, refs, by_ref):
    """-> [Alt MPN, Alt note] for one group. MPNs get their own column so an
    assembler can read them as-is; notes are kept, not dropped, because some say
    what else must change ("verify other passives")."""
    alts = {ref: by_ref.get(ref, {}).get("alt", "") for ref in refs}
    values = set(alts.values())
    if len(values) > 1:
        # Merge rather than pick one: the reader then sees every option.
        detail = "; ".join(f"{ref}={v or '(none)'}" for ref, v in alts.items())
        print(f"::warning::[bom] {group}: grouped parts have different `alt` fields, "
              f"the BOM lists them all. {detail}")
    parsed = []
    for v in sorted(values):
        parsed += [p for p in parse_alt(v) if p not in parsed]
    mpns = [m for m, _ in parsed if m]
    notes = [(f"{m}: {n}" if len(parsed) > 1 and m else n) for m, n in parsed if n]
    return [", ".join(mpns), "; ".join(notes)]

def _postprocess_bom(csv_path, sch):
    """Check PART_FIELDS per group and append the alt columns. -> [error]."""
    by_ref = _fields_by_ref(sch)
    with open(csv_path, newline="") as f:
        rows = list(csv.reader(f))
    if not rows:
        return []
    cols = {h: i for i, h in enumerate(rows[0])}
    rows[0] += ["Alt MPN", "Alt note"]
    errors = []
    for r in rows[1:]:
        refs = _expand_refs(r[0])
        for field in PART_FIELDS:
            values = {ref: by_ref.get(ref, {}).get(field, "") for ref in refs}
            merged = merge_field(values.values())
            if merged is None:
                errors.append(field_conflict(r[0], field, values))
            elif field in cols:
                r[cols[field]] = merged
        r += _alt_cells(r[0], refs, by_ref)
    with open(csv_path, "w", newline="") as f:
        csv.writer(f).writerows(rows)
    return errors

def generate_bom(sch, out_csv, readable_footprints=True):
    """Grouped assembly BOM (CSV) via kicad-cli, DNP excluded. The first columns
    match Kicad_bom_sync's xlsx (BOM.py header_names) minus its 'Sync' column, so
    the CSV diffs cleanly against the sync BOM. 'Alt MPN' and 'Alt note' (second
    sources from the `alt` field) come last to keep that alignment.
    readable_footprints post-processes the Footprint column like Kicad_bom_sync
    (readable + minimal v1/v2 diff). -> [error] for PART_FIELDS that disagree
    within a group; the CSV is still written, so the conflict can be read."""
    cli("sch", "export", "bom", "--exclude-dnp",
        "--group-by", "Value,Footprint",
        "--fields", "Reference,Footprint,Value,rating,QUANTITY,Manufacturer,MPN,Farnell,Mouser,Digikey",
        "--labels", "Ref,Footprint,Value,Rating,Qty,Manufacturer,MPN,Farnell,Mouser,Digikey",
        "-o", out_csv, sch)
    if readable_footprints:
        _translate_bom_footprints(out_csv)
    return _postprocess_bom(out_csv, sch)

def package_stem(kind, stem):
    """<kind>__<board>__<date>[_<build>] -- the shared naming for both deliverable
    zips. The build number comes from CI ($BUILD_NUMBER, else GitHub's sequential
    $GITHUB_RUN_NUMBER) and is simply omitted for a local build, so a hand-built
    package is never mistaken for a numbered CI one."""
    build = (os.environ.get("BUILD_NUMBER") or os.environ.get("GITHUB_RUN_NUMBER") or "").strip()
    return f"{kind}__{stem}__{datetime.date.today().isoformat()}" + (f"_{build}" if build else "")


# Default render view: tilted 15 deg away and turned 5 deg, which looks like a
# photo of a board on a desk; straight top-down lighting reads flat and synthetic.
RENDER_ROTATE = "-15,0,-5"

# Layers a finished board physically shows, as KiCad 9+ layer IDs (the numbering
# kicad-cli uses at runtime; older files are renumbered on load, so the board's own
# file version does not matter). Copper is every even ID -- F.Cu 0, B.Cu 2, In1.Cu 4
# ... In30.Cu 62 -- so 2-layer, 4-layer and 6-layer boards need no special casing.
# The rest: F/B.Mask 1/3, F/B.SilkS 5/7, F/B.Paste 13/15, Edge.Cuts 25. Everything
# else stays hidden -- Dwgs/Cmts/Eco, Fab, CrtYd, Adhesive, Margin, and every User.N
# (odd IDs from 39), which is where Coating, Impedance, enclosure outlines and the
# like live under whatever name the designer gave them.
PHYSICAL_LAYER_IDS = set(range(0, 64, 2)) | {1, 3, 5, 7, 13, 15, 25}


def visible_layers_mask(ids):
    """-> a .kicad_prl "visible_layers" value: 128 bits, most significant first, in
    8-hex-digit groups -- the exact form KiCad 10 writes."""
    h = f"{sum(1 << i for i in ids):032x}"
    return "_".join(h[i:i + 8] for i in range(0, 32, 8))


def kicad_config_version():
    """-> (major, "10.0"): the version and the $KICAD_CONFIG_HOME subdirectory it reads."""
    p = subprocess.run(["kicad-cli", "version"], capture_output=True, text=True)
    m = re.match(r"\s*(\d+)\.(\d+)", p.stdout or "")
    if not m:
        sys.exit(f"release: cannot parse `kicad-cli version`: {p.stdout!r}")
    return int(m.group(1)), f"{m.group(1)}.{m.group(2)}"


def render_board(pcb, cdir, stem, preset, rotate, hide_dnp, hide_virtual):
    """Top and bottom 3D renders of the board AS DELIVERED: physical layers only,
    and without the bodies the STEP leaves out.

    `pcb render` has no filter flags (measured on 10.0.5: only --preset and
    --variant), but it does obey the two settings files the 3D viewer uses:

      * 3d_viewer.json, read from $KICAD_CONFIG_HOME/<version>/, holds
        show_footprints_dnp and show_footprints_virtual. "Virtual" is the same
        group --no-unspecified drops from the STEP: footprint type neither SMD nor
        through-hole. A private config dir makes both explicit instead of
        inheriting whatever the machine's user last clicked.
      * <board>.kicad_prl holds the board editor's visible_layers, which the
        follow_pcb_editor preset uses as its layer set. Absent, every layer is on
        -- that is how a design-only Dwgs.User fill ended up painted over a board.
        (3d_viewer.json's show_drawings does NOT override it; measured.)

    The .kicad_prl belongs to the designer, so the render runs from an alias of
    the board BESIDE the original (make_board_alias): ${KIPRJMOD} and relative
    model paths resolve exactly as for the STEP, and cleanup removes the alias,
    our .kicad_prl and whatever sidecars kicad-cli wrote next to it."""
    major, ver = kicad_config_version()
    pd, fn = os.path.split(os.path.abspath(pcb))
    board = os.path.splitext(fn)[0]
    rpcb, cleanup = make_board_alias(pd, board, board + "-customer-render")
    cfg = tempfile.mkdtemp(prefix="kicad-render-cfg-")
    try:
        if preset == "follow_pcb_editor":
            if major < 9:                     # layer IDs were renumbered in KiCad 9
                print(f"::warning::[release] kicad-cli {ver}: layer IDs predate KiCad 9, "
                      f"renders may show non-physical layers")
            else:
                with open(os.path.splitext(rpcb)[0] + ".kicad_prl", "w") as f:
                    json.dump({"board": {"visible_layers":
                                         visible_layers_mask(PHYSICAL_LAYER_IDS)}}, f)
        os.makedirs(os.path.join(cfg, ver))
        with open(os.path.join(cfg, ver, "3d_viewer.json"), "w") as f:
            json.dump({"render": {"show_footprints_dnp": not hide_dnp,
                                  "show_footprints_virtual": not hide_virtual}}, f)
        # Keep the user's path variables (KICAD*_3DMODEL_DIR, custom libraries) when
        # they are defined in KiCad's GUI rather than the environment.
        home = os.environ.get("KICAD_CONFIG_HOME") or os.path.join(
            os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config"), "kicad")
        common = os.path.join(home, ver, "kicad_common.json")
        if os.path.isfile(common):
            shutil.copyfile(common, os.path.join(cfg, ver, "kicad_common.json"))
        env = dict(os.environ, KICAD_CONFIG_HOME=cfg)
        view = ["--rotate", rotate, "--zoom", "0.9"] if rotate else []
        print(f"[release] renders: layer preset '{preset}'"
              + (", physical layers only" if preset == "follow_pcb_editor" else "")
              + f", DNP {'hidden' if hide_dnp else 'shown'}"
              + f", virtual {'hidden' if hide_virtual else 'shown'}"
              + (f", rotated {rotate}" if rotate else ""))
        for side in ("top", "bottom"):
            cli("pcb", "render", "--side", side, "--quality", "high", "--background", "opaque",
                "--preset", preset, *view, "-o", f"{cdir}/{stem}-render-{side}.png", rpcb,
                env=env)
    finally:
        cleanup()
        shutil.rmtree(cfg, ignore_errors=True)


def generate_customer(pcb, sch, cdir, stem, exclude_dnp=True, preset="follow_pcb_editor",
                      layers=None, exclude_unspecified=True, rotate=RENDER_ROTATE):
    """CUSTOMER deliverables (NOT the fab zip): STEP, schematic PDF, top/bottom 3D
    renders, and -- if $KICAD_IBOM_DIR points at InteractiveHtmlBom -- an
    interactive HTML BOM.

    The STEP is what a customer fit-checks their enclosure against, so it must be
    COMPLETE or absent -- never quietly hollow. kicad-cli disagrees: a model it
    cannot resolve is one stdout line and exit 0, and `pcb render` does not even
    say that much (measured: silent, exit 0, components simply missing from the
    image). NOTE the asymmetry: only the STEP's output is scanned by
    model_failures() and deleted if hollow -- a render whose models silently
    failed to load still ships, because kicad-cli says nothing for us to scan.
    model3d_lint running BEFORE any export is the real defence for renders; what
    is enforced here is only that a render must not fail outright. The iBOM stays
    optional (heavier deps, not a deliverable anyone dimensions against).

    exclude_dnp puts `--no-dnp` on the STEP so it shows the board AS ASSEMBLED,
    consistent with the pick&place and BOM which already drop DNP parts.
    exclude_unspecified adds `--no-unspecified`, which drops the bodies of parts
    whose footprint type is neither SMD nor through-hole -- mechanical mock-ups,
    mating connectors, enclosure stand-ins. Those are not fitted and not optional
    either, so DNP is the wrong word for them and this is the switch that means
    what it says.

    render_board() applies the same two exclusions to the renders, so the PNGs
    and the STEP in one customer zip show the same assembly.

    preset picks the render's layer visibility. The kicad-cli default,
    'follow_plot_settings', shows every layer we PLOT -- which includes the
    non-physical fab-intent layers (Impedance, Coating.top/bottom), so they paint
    coloured films over the board and hide the silkscreen. 'follow_pcb_editor'
    follows the board editor's visible layers, which render_board() pins to the
    physical ones -- so the designer's own gitignored .kicad_prl never leaks in.

    rotate is kicad-cli's --rotate 'X,Y,Z' in degrees: a slight tilt reads more
    naturally than a dead top-down view, whose lighting flattens everything. ""
    renders straight on."""
    if os.path.isdir(cdir):
        shutil.rmtree(cdir)
    os.makedirs(cdir)
    step = (["pcb", "export", "step", "--subst-models"]
            + (["--no-dnp"] if exclude_dnp else [])
            + (["--no-unspecified"] if exclude_unspecified else []))
    print(f"[release] STEP: DNP parts {'excluded (as assembled)' if exclude_dnp else 'INCLUDED'}"
          f", Unspecified-type parts {'excluded' if exclude_unspecified else 'INCLUDED'}")
    out = cli(*step, "-o", f"{cdir}/{stem}.step", pcb)
    bad = model_failures(out)
    for line in bad:
        print(f"::error::[release] STEP export: {line}")
    if bad:
        os.remove(f"{cdir}/{stem}.step")                 # never ship a hollow STEP
        sys.exit(f"release: {len(bad)} 3D model(s) missing from the STEP -- see errors above")
    cli("sch", "export", "pdf", "-o", f"{cdir}/{stem}-schematic.pdf", sch)
    # Layout PDF: one page per layer, with the board outline drawn on EVERY page
    # (--common-layers) so each layer can be read in context instead of floating
    # in space. Plots the passed `layers` -- the SAME set the gerber export used --
    # so the PDF documents what is manufactured and cannot drift from the gerbers.
    print(f"[release] layout PDF: {len(layers)} fab layer(s), Edge.Cuts on every page")
    cli("pcb", "export", "pdf", "--mode-multipage", "--include-border-title",
        "--common-layers", "Edge.Cuts", "--layers", ",".join(layers),
        "-o", f"{cdir}/{stem}-layout.pdf", pcb)
    render_board(pcb, cdir, stem, preset, rotate, exclude_dnp, exclude_unspecified)
    generate_ibom(pcb, cdir)


IBOM_REPO = "https://github.com/openscopeproject/InteractiveHtmlBom.git"

def ibom_entry(pcb):
    """-> path to generate_interactive_bom.py, cloning InteractiveHtmlBom if needed.

    $KICAD_IBOM_DIR wins and may point at either the repo root or the inner
    InteractiveHtmlBom/ package -- the entry script lives in the latter, and
    getting that wrong is the usual reason iBOM 'isn't configured'."""
    for base in ([os.environ["KICAD_IBOM_DIR"]] if os.environ.get("KICAD_IBOM_DIR") else []):
        for cand in (os.path.join(base, "generate_interactive_bom.py"),
                     os.path.join(base, "InteractiveHtmlBom", "generate_interactive_bom.py")):
            if os.path.isfile(cand):
                return cand
        print(f"::warning::[release] $KICAD_IBOM_DIR={base} holds no generate_interactive_bom.py")
        return None

    dst = os.path.join(os.path.dirname(os.path.abspath(pcb)), ".ibom")
    entry = os.path.join(dst, "InteractiveHtmlBom", "generate_interactive_bom.py")
    if not os.path.isfile(entry):                     # ~2MB, shallow -- cheap enough to just do
        shutil.rmtree(dst, ignore_errors=True)
        print(f"[release] fetching InteractiveHtmlBom -> {dst}")
        p = subprocess.run(["git", "clone", "--quiet", "--depth=1", IBOM_REPO, dst],
                           capture_output=True, text=True)
        if p.returncode or not os.path.isfile(entry):
            print(f"::warning::[release] could not fetch InteractiveHtmlBom: {p.stderr.strip()}")
            return None
    return entry


def generate_ibom(pcb, cdir):
    """Interactive HTML BOM -- an assembly aid, not a dimensional deliverable, so
    it warns rather than gating (it needs KiCad's pcbnew python bindings, which a
    plain python3 does not have). The failure is now LOUD with kicad/iBOM's own
    output, instead of the silent skip it used to be."""
    entry = ibom_entry(pcb)
    if not entry:
        print("::warning::[release] interactive HTML BOM skipped -- see above")
        return
    # --dest-dir is documented as relative to the board file.
    dest = os.path.relpath(cdir, os.path.dirname(os.path.abspath(pcb)))
    cmd = [sys.executable, entry, "--no-browser", "--dest-dir", dest, pcb]
    # iBOM finds <board dir>/ibom.config.ini on its own -- but IGNORES it unless
    # --use-ini is passed, which is why a committed config silently did nothing.
    # With it, the ini becomes argparse *defaults*, so the flags we pass here still
    # win (notably --dest-dir and --no-browser, which the ini would otherwise
    # override with bom_dest_dir / open_browser=1).
    if os.path.isfile(os.path.join(os.path.dirname(os.path.abspath(pcb)), "ibom.config.ini")):
        cmd.insert(2, "--use-ini")
        print("[release] iBOM: using the project's ibom.config.ini")
    else:
        # No project config: pick defaults that make it an ASSEMBLY aid rather than
        # a parts list -- unfitted parts dropped, MPN/rating visible, pin 1 marked.
        cmd[2:2] = ["--dnp-field", "kicad_dnp",          # KiCad's native DNP attribute
                    "--show-fields", "Value,Footprint,MPN,rating",
                    "--highlight-pin1", "selected", "--show-fabrication"]
        print("[release] iBOM: no ibom.config.ini -- using built-in defaults")
    # iBOM constructs a wx.App() unconditionally -- even in CLI mode with
    # --no-browser -- and that needs an X display, which no CI container has.
    # A virtual framebuffer satisfies it; nothing is ever drawn.
    if not os.environ.get("DISPLAY") and shutil.which("xvfb-run"):
        cmd = ["xvfb-run", "-a"] + cmd
    p = subprocess.run(cmd, capture_output=True, text=True)
    made = glob.glob(os.path.join(cdir, "*.html"))
    if p.returncode or not made:
        out = (p.stdout or "") + (p.stderr or "")
        print("::warning::[release] interactive HTML BOM failed")
        if "Unable to access the X Display" in out:
            print("::warning::[release] iBOM needs a display (it calls wx.App() even with "
                  "--no-browser). Install xvfb in this job so it can run under xvfb-run: "
                  "apt-get install -y xvfb")
        if "No module named 'pcbnew'" in out:
            # By far the most common cause: iBOM parses the board through KiCad's
            # own swig bindings, which a bare python3 has no idea about.
            print(f"::warning::[release] {os.path.basename(sys.executable)} cannot import 'pcbnew'"
                  f" -- run this in a KiCad image (the CI ones have it), or point PYTHONPATH at"
                  f" KiCad's dist-packages")
        for line in out.splitlines()[-15:]:
            print(f"    | {line}")
        return
    print(f"[release] interactive HTML BOM: {os.path.basename(made[0])}")

# ----------------------------- extractors (read structured exports) -----------------------------
def extract_gbrjob(outdir):
    jobs = glob.glob(os.path.join(outdir, "*.gbrjob"))
    if not jobs:
        sys.exit("release: no .gbrjob produced -- gerber export failed?")
    d = json.load(open(jobs[0]))
    gs = d.get("GeneralSpecs", {})
    ms = d.get("MaterialStackup", [])
    copper = [m for m in ms if m.get("Type") == "Copper"]
    diel = [m for m in ms if m.get("Type") == "Dielectric"]
    smask = next((m for m in ms if m.get("Type") == "SolderMask"), {})
    fin = (gs.get("Finish") or "").strip()
    if fin.lower() == "none":                        # KiCad writes literal "None" when unset
        fin = ""
    return {
        "size": gs.get("Size", {}),
        "thickness": gs.get("BoardThickness"),
        "layers": gs.get("LayerNumber"),
        "finish": fin,
        "impedance": bool(gs.get("ImpedanceControlled")),
        "soldermask_color": smask.get("Color", ""),
        "copper": copper,
        "dielectric": diel,
        # (file name, Gerber X2 file function), for the README's file list
        "files": [(os.path.basename(f.get("Path", "")), f.get("FileFunction", ""))
                  for f in d.get("FilesAttributes", [])],
        "drills": sorted(os.path.basename(f) for f in glob.glob(os.path.join(outdir, "*.drl"))),
        "job": os.path.basename(jobs[0]),
    }

def extract_edge_width(outdir):
    """Edge.Cuts cut-line width, read from the generated gerber aperture. The fab
    routes on the outline CENTERLINE, but .gbrjob Size is the bounding box that
    INCLUDES this stroke -- so the true board size is gbrjob Size minus this."""
    # kicad-cli names Edge.Cuts *.gm1 (Protel ext) by default, *.gbr with Protel
    # extensions off -- match any extension.
    for f in glob.glob(os.path.join(outdir, "*Edge_Cuts*")):
        m = re.search(r"%ADD\d+C,([\d.]+)", open(f).read())
        if m:
            return float(m.group(1))
    return 0.0

def extract_tenting(pcb):
    """The one .kicad_pcb parse: the (setup ...) via-protection block (no export carries it)."""
    t = open(pcb).read()
    setup = t[t.find("(setup"):t.find("(setup") + 4000]
    def pair(name):
        m = re.search(r"\(%s\s*\(front (\w+)\)\s*\(back (\w+)\)" % name, setup)
        return (m.group(1) == "yes", m.group(2) == "yes") if m else (False, False)
    def flag(name):
        m = re.search(r"\(%s (\w+)\)" % name, setup)
        return bool(m and m.group(1) == "yes")
    tent_f, tent_b = pair("tenting")
    cov_f, cov_b = pair("covering")
    plug_f, plug_b = pair("plugging")
    return {"tenting": (tent_f, tent_b), "covering": (cov_f, cov_b),
            "plugging": (plug_f, plug_b), "capping": flag("capping"), "filling": flag("filling")}

def _pos_refs(path):
    """-> {ref: side} from a kicad-cli pos CSV. Uses a real CSV reader: a value
    may contain commas (e.g. an LED valued 'Green, 570 nm'), which naive
    comma-splitting would shift into the wrong column (mis-reporting the side)."""
    out = {}
    if not os.path.isfile(path):
        return out
    with open(path, newline="") as f:
        rows = list(csv.reader(f))
    if not rows:
        return out
    hdr = [h.strip().lower() for h in rows[0]]
    ri = hdr.index("ref") if "ref" in hdr else 0
    si = hdr.index("side") if "side" in hdr else len(hdr) - 1
    for r in rows[1:]:
        if len(r) > max(ri, si):
            out[r[ri].strip()] = r[si].strip().lower()
    return out

def extract_pos(outdir):
    """-> (all_placed {ref: 'top'|'bottom'}, smd_ref_set)."""
    allp = {r: ("top" if s in ("top", "front") else "bottom")
            for r, s in _pos_refs(os.path.join(outdir, "all-pos.csv")).items()}
    smd = set(_pos_refs(os.path.join(outdir, "smd-pos.csv")))
    return allp, smd

def count_assembly(pos_all, pos_smd, bom):
    """SMD/THT x side counts over BOM parts that are actually placed -- excludes
    test points / fiducials / logos that are placed but not purchased BOM parts."""
    counts = {"smd": {"top": 0, "bottom": 0}, "tht": {"top": 0, "bottom": 0}}
    for ref, side in pos_all.items():
        if ref in bom:
            counts["smd" if ref in pos_smd else "tht"][side] += 1
    return counts

def bom_refs(sch):
    """Refs that SHOULD be placed: every component minus native-flagged
    (dnp / exclude_from_bom / exclude_from_pos_files) and legacy-DNP-marked.
    Detection is a proven superset of Kicad_bom_sync's -- see internal/kicad_netlist.py."""
    fd, xml = tempfile.mkstemp(suffix=".xml"); os.close(fd)
    cli("sch", "export", "netlist", "--format", "kicadxml", "-o", xml, sch)
    comps = K.parse(xml)
    os.unlink(xml)
    return {c.ref for c in comps if not K.not_placed(c)}

# ----------------------------- resolve -----------------------------
SIDES = ("top", "bottom")
def sides_with_parts(counts):
    return [s for s in SIDES if counts["smd"][s] or counts["tht"][s]]

def resolve(cfg, tent, counts):
    warn = []
    asm_cfg = cfg.get("assembly", {}).get("sides", "auto")
    if asm_cfg == "none":
        asm = []
    elif asm_cfg in ("auto", ""):
        asm = sides_with_parts(counts)
    elif asm_cfg == "both":
        asm = list(SIDES)
    else:
        asm = [{"btm": "bottom"}.get(asm_cfg, asm_cfg)]
    # cross-check: a populated side excluded from assembly
    for s in sides_with_parts(counts):
        if s not in asm:
            warn.append(f"side '{s}' has placed parts but assembly.sides='{asm_cfg}' excludes it")

    force = cfg.get("stencil", {}).get("force", "")
    if force == "none":
        stencil = []
    elif force in ("", "auto"):
        stencil = [s for s in asm if counts["smd"][s]]     # SMD sides being assembled
    elif force == "both":
        stencil = list(SIDES)
    else:
        stencil = [{"btm": "bottom"}.get(force, force)]
    for s in asm:                                          # SMD side assembled without a stencil
        if counts["smd"][s] and s not in stencil:
            warn.append(f"SMD on '{s}' is assembled but no stencil (stencil.force='{force}')")

    # via treatment cross-check (config string vs extracted KiCad flags)
    vt = cfg.get("fab", {}).get("via_treatment", "any").lower()
    filled = tent["filling"] or any(tent["plugging"])
    if vt not in ("any", ""):
        if "fill" in vt and not filled:
            warn.append(f"via_treatment='{vt}' but KiCad has no plugging/filling set")
        if "tent" in vt and not any(tent["tenting"]):
            warn.append(f"via_treatment='{vt}' but KiCad tenting is off")
    return {"assembly": asm, "stencil": stencil, "warn": warn}

def via_summary(tent):
    parts = []
    if all(tent["tenting"]):
        parts.append("tented both sides")
    elif any(tent["tenting"]):
        parts.append("tented " + ("top" if tent["tenting"][0] else "bottom"))
    else:
        parts.append("not tented")
    if tent["filling"]:
        parts.append("filled")
    if any(tent["plugging"]):
        parts.append("plugged")
    return ", ".join(parts)

# ----------------------------- emit -----------------------------
def _dec(x):
    return str(x).replace(",", ".")          # KiCad job file uses locale decimal comma

def _color(gbr, fab):
    c = fab.get("soldermask_color", "any")    # prefer the human name from config
    return c if c not in ("any", "") else (gbr["soldermask_color"] or "any")

def emit_spec(cfg, gbr, tent, counts, res):
    sz = gbr["size"]
    fab = cfg.get("fab", {})
    req = cfg.get("requirements", {})
    L = []
    L += ["# GENERATED -- do not hand-edit. Resolved from the KiCad design + release.toml.",
          "# Commit this; CI 'release --drift' fails if it stops matching (catches accidental",
          "# layer-count / assembly-side / via / stackup changes). Comments = source.", ""]
    L += ["[board]",
          f'size_mm          = "{sz.get("X","?")} x {sz.get("Y","?")}"   # Edge.Cuts centerline (.gbrjob bbox - {gbr.get("edge_width",0)}mm stroke)',
          f'thickness_mm     = {gbr["thickness"]}   # .gbrjob -- Board Setup > Physical Stackup',
          f'layer_count      = {gbr["layers"]}   # .gbrjob LayerNumber -- Board Setup > Physical Stackup',
          f'soldermask_color = "{_color(gbr, fab)}"   # release.toml [fab] (or .gbrjob MaterialStackup)',
          f'surface_finish   = "{gbr["finish"] or fab.get("surface_finish","any")}"   # .gbrjob Finish (else release.toml [fab])',
          f'impedance        = "{cfg.get("stackup",{}).get("spec","standard")}"   # release.toml [stackup] spec (standard|impedance|controlled)',
          ""]
    L += ["[via]",
          f'treatment = "{via_summary(tent)}"   # .kicad_pcb tenting/plugging/filling -- Board Setup > Solder Mask/Paste',
          ""]
    L += ["[assembly]",
          f'sides         = {json.dumps(res["assembly"])}   # from release.toml assembly.sides (auto->derived from placement)',
          f'smd_top       = {counts["smd"]["top"]}   # pick&place (--smd-only --exclude-dnp)',
          f'smd_bottom    = {counts["smd"]["bottom"]}',
          f'tht_top       = {counts["tht"]["top"]}   # pick&place (through-hole, --exclude-dnp)',
          f'tht_bottom    = {counts["tht"]["bottom"]}',
          f'stencil_sides = {json.dumps(res["stencil"])}   # auto: SMD sides being assembled (or stencil.force)',
          ""]
    L += ["[stackup]",
          f'spec = "{cfg.get("stackup",{}).get("spec","standard")}"   # release.toml -- standard | impedance | controlled',
          "# layers below: .gbrjob MaterialStackup -- Board Setup > Physical Stackup"]
    n = 0
    for m in gbr["copper"]:
        n += 1
        L.append(f'[[stackup.layer]]  # copper')
        L.append(f'  n = {n}; name = "{m.get("Name")}"; copper_um = {round(float(m.get("Thickness",0))*1000)}')
    for m in gbr["dielectric"]:
        L.append(f'[[stackup.dielectric]]')
        L.append(f'  material = "{m.get("Material")}"; thickness_mm = {_dec(m.get("Thickness"))}; er = {_dec(m.get("DielectricConstant"))}; tan_d = {_dec(m.get("LossTangent"))}')
    L += ["", "[requirements]",
          f'rohs    = {str(bool(req.get("rohs", True))).lower()}   # release.toml [requirements]',
          f'ul94_v0 = {str(bool(req.get("ul94_v0", True))).lower()}   # release.toml [requirements]',
          ""]
    return "\n".join(L) + "\n"

def _copper_summary(copper):
    ths = {round(float(m.get("Thickness", 0)) * 1000) for m in copper}
    if len(ths) == 1:
        return f"copper {next(iter(ths))}um on all {len(copper)} layers"
    return "copper " + ", ".join(f"{round(float(m.get('Thickness',0))*1000)}um {m.get('Name')}" for m in copper)

def _stackup_layers(gbr, with_dkdf=False):
    """Per-layer stackup as separate bullets: 'L1: 35um copper (F.Cu)', then the
    dielectric below it, etc., naming each copper gerber layer."""
    lines, diel = [], gbr["dielectric"]
    for i, cu in enumerate(gbr["copper"]):
        lines.append(f"- L{i+1}: {round(float(cu.get('Thickness',0))*1000)}um copper ({cu.get('Name')})")
        if i < len(diel):
            d = diel[i]
            extra = f" (Dk {_dec(d.get('DielectricConstant'))}, Df {_dec(d.get('LossTangent'))})" if with_dkdf else ""
            lines.append(f"- {_dec(d.get('Thickness'))}mm {d.get('Material')}{extra}")
    return lines

def _impedance_str(spec, note):
    """Impedance line. The tool auto-references the marked Impedance gerber, so the
    note stays purely about the targets."""
    if spec == "standard":
        return "none"
    tail = "marked on the Impedance gerber"
    return f"{note}; {tail}" if note else tail

def stackup_lines(cfg, gbr):
    """Stackup + impedance at ONE strictness -- config [stackup] spec:
      standard   -> any standard N-layer at the finished thickness; no impedance
      impedance  -> impedance targets binding; stackup reference-only (substitution ok)
      controlled -> exact dielectric build is binding"""
    su = cfg.get("stackup", {})
    spec, note = su.get("spec", "standard"), su.get("impedance_note", "")
    th, n = gbr["thickness"], gbr["layers"]
    cu_um = round(float(gbr["copper"][0].get("Thickness", 0)) * 1000) if gbr["copper"] else "?"
    mat = gbr["dielectric"][0].get("Material") if gbr["dielectric"] else "FR4"   # KiCad material string
    if spec == "standard":
        return ["## Stackup",
                f"- Any standard {n}-layer {mat}, finished {th} mm; copper {cu_um}um each layer.",
                "- Impedance control: none"]
    if spec == "impedance":
        return (["## Stackup", "",
                 "Reference stackup (informational, substitution permitted):"]
                + _stackup_layers(gbr, with_dkdf=False)
                + ["", "Requirements:",
                   f"- Finished thickness: {th} mm +/- 10%",
                   f"- Copper: {cu_um}um on each layer",
                   f"- Material: {mat}, Tg >= 150 C",
                   f"- Impedance: {_impedance_str(spec, note)}"])
    return (["## Stackup -- controlled (build exactly)", "",
             "Stackup (binding):"]
            + _stackup_layers(gbr, with_dkdf=True)
            + ["", "Requirements:",
               f"- Finished thickness: {th} mm +/- 10%",
               f"- Impedance: {_impedance_str(spec, note)}"])

def special_sections(fab):
    """Sections for special-process layers -- currently conformal coating (any
    special layer whose name contains 'coating')."""
    layers = fab.get("special_layers", []) or []
    coating = [l for l in layers if "coating" in l.lower()]
    other = [l for l in layers if "coating" not in l.lower()]
    out = []
    if coating:
        sides = []
        if any("top" in l.lower() for l in coating): sides.append("top")
        if any("bot" in l.lower() for l in coating): sides.append("bottom")
        out += ["## Conformal coating",
                f"Apply conformal coating to {' + '.join(sides) if sides else 'the board'}.",
                "Cover all components and pads EXCEPT the areas drawn on these gerber layers:"]
        out += [f"- {l}" for l in coating] + [""]
    if other:
        out += ["## Special layers"] + [f"- {l}" for l in other] + [""]
    return out

SIDE = {"Top": "top", "Bot": "bottom", "Inr": "inner"}


def _plain(lines):
    """Helper output written for markdown ('## X', '- x') as plain text, so the whole
    README reads the same in any viewer."""
    out = []
    for line in lines:
        if line.startswith("## "):
            out += [line[3:], "-" * len(line[3:])]
        elif line.startswith("- "):
            out.append("  " + line[2:])
        else:
            out.append(line)
    return out


def special_requests(fab):
    """[fab] notes: one text, or a list of texts (each its own numbered request)."""
    notes = fab.get("notes", "")
    items = notes if isinstance(notes, list) else [notes]
    return [str(n).strip() for n in items if str(n).strip() and str(n).strip().lower() != "any"]


def _layer(path, name):
    """'<name>-F_Cu.gtl' -> 'F_Cu': the shop sees the layer, not the full file name."""
    base = os.path.splitext(os.path.basename(path))[0]
    return base[len(name) + 1:] if base.startswith(name + "-") else base


def files_section(gbr, name):
    """Which file is which layer, from the Gerber X2 file functions in the job file.
    Layer names, not full file names: the list is for finding a file, not for
    reading line by line."""
    files = gbr.get("files") or []
    if not files:
        return []
    def layers(kind):
        return [(_layer(f, name), fn.split(",")) for f, fn in files if fn.split(",")[0] == kind]
    copper = sorted(layers("Copper"), key=lambda x: int(x[1][1][1:]) if len(x[1]) > 1 else 0)
    cu = []
    for i, (lay, fn) in enumerate(copper):
        tag = fn[1] if len(fn) > 1 else ""
        side = SIDE.get(fn[2], "") if len(fn) > 2 and fn[2] != "Inr" else ""
        cu.append(f"{lay} ({tag}{' ' + side if side else ''})")
    rows = [("Copper", ", ".join(cu)),
            ("Solder mask", ", ".join(l for l, _ in layers("SolderMask"))),
            ("Silkscreen", ", ".join(l for l, _ in layers("Legend"))),
            ("Paste", ", ".join(l for l, _ in layers("SolderPaste"))),
            ("Outline", ", ".join(l for l, _ in layers("Profile"))),
            ("Assembly", ", ".join(l for l, _ in layers("AssemblyDrawing")))]
    L = ["Files", "-----", f"Gerbers, named {name}-<layer>:"]
    L += [f"  {k:<13} {v}" for k, v in rows if v]
    drills = gbr.get("drills") or []
    if drills:
        kinds = [f"{_layer(d, name)}.drl ({'non-plated' if 'NPTH' in d.upper() else 'plated'})"
                 for d in sorted(drills, key=lambda d: "NPTH" in d.upper())]
        L.append(f"Drill:     {', '.join(kinds)}")
    if gbr.get("job"):
        L.append(f"Job file:  {gbr['job']}  (layers and stackup, for CAM import)")
    return L + [""]


def emit_readme(cfg, gbr, tent, counts, res, name):
    """The manufacturing instructions, for a person at the fab or PCBA shop: what to
    make first, then the PCB, the assembly with everything it needs in one place,
    the standard notes, the board's own special requests, and the file list last."""
    import textwrap
    sz = gbr["size"]
    fab = cfg.get("fab", {})
    req = cfg.get("requirements", {})
    flex = fab.get("flex", "none")
    pcb_type = "FR-4" if flex in ("none", "") else flex
    designer = str(cfg.get("board", {}).get("designer", "")).strip() or "the designer"
    finish = gbr["finish"] or fab.get("surface_finish", "any")
    if str(finish).strip().lower() in ("any", "") and req.get("rohs", True):
        finish = "any lead-free (RoHS)"     # "any" alone also allows leaded HASL
    sides = res["assembly"] or []
    stencil = res.get("stencil") or []
    if not sides:
        what, head = "not assembled (bare PCB)", "Assembly: none (bare PCB)"
    elif len(sides) > 1:
        what, head = "assembled on BOTH sides (top and bottom)", "Assembly: BOTH sides (top and bottom)"
    else:
        what = f"assembled on the {sides[0].upper()} side only"
        head = f"Assembly: {sides[0].upper()} side only"
    requests = special_requests(fab)
    title = f"{name}  -  manufacturing instructions"
    L = ["=" * len(title), title, "=" * len(title), "",
         f"Summary: {gbr['layers']}-layer {pcb_type} PCB, {what}."]
    if requests:
        L.append(f"         See SPECIAL REQUESTS below ({len(requests)}).")
    L.append("")

    su = cfg.get("stackup", {})
    standard = su.get("spec", "standard") == "standard"
    cu_um = round(float(gbr["copper"][0].get("Thickness", 0)) * 1000) if gbr["copper"] else "?"
    material = f"{pcb_type}{', UL94 V-0' if req.get('ul94_v0', True) else ''}"
    L += ["PCB", "---",
          f"Size:            {sz.get('X','?')} x {sz.get('Y','?')} mm  (outline: Edge_Cuts)",
          f"Layers:          {gbr['layers']} copper, {gbr['thickness']} mm, {material}"]
    if standard:
        L.append(f"Stackup:         any standard {gbr['layers']}-layer stackup, {cu_um} um copper, "
                 f"no impedance control")
    else:
        L.append("Stackup:         see STACKUP below")
    L += [f"Surface finish:  {finish}",
          f"Colours:         {_color(gbr, fab)} solder mask, {fab.get('silkscreen_color', 'any')} silkscreen",
          f"Vias:            {via_summary(tent)}"]
    if not req.get("rohs", True):
        L.append("RoHS:            not required")
    if req.get("ipc_class"):
        L.append(f"IPC class:       {req['ipc_class']}")
    L.append("")
    if not standard:
        L += _plain(stackup_lines(cfg, gbr)) + [""]
    L += _plain(special_sections(fab))

    L += [head, "-" * len(head)]
    if sides:
        def parts(side):
            smd, tht = counts["smd"][side], counts["tht"][side]
            return f"{smd} SMD" + (f" + {tht} through-hole" if tht else "")
        if len(sides) == 1:
            L.append(f"Parts:              {parts(sides[0])}, all on {sides[0]}")
        else:
            L += [f"Parts:              {sides[0]}: {parts(sides[0])}"] + \
                 [f"                    {s}: {parts(s)}" for s in sides[1:]]
        fabl = {"top": "F_Fab", "bottom": "B_Fab"}
        L += [f"BOM:                BOM_{name}.csv  (see notes 1 and 2)",
              "Pick & place:       all-pos.csv  (smd-pos.csv: SMD parts only)"]
        if len(sides) == 1:
            L.append(f"Assembly drawing:   {fabl[sides[0]]}  (outlines and designators)")
        else:
            L.append("Assembly drawings:  " + ", ".join(f"{fabl[s]} ({s})" for s in sides))
    if stencil:
        if len(stencil) == 1:
            L.append(f"Stencil:            {stencil[0]} only  ({paste_name(stencil[0])})")
        else:
            L.append("Stencils:           two: " + " and ".join(f"{s} ({paste_name(s)})" for s in stencil))
    elif sides:
        L.append("Stencil:            none")
    L.append("")

    wrap = lambda text, n: textwrap.fill(text, 78, initial_indent=f"{n}. ", subsequent_indent="   ")
    if sides:
        L += ["Notes", "-----",
              wrap(f"The BOM is leading. Do not place parts that are not in the BOM. "
                   f"If in doubt, contact {designer}.", 1),
              wrap(f"Use high-quality original parts as listed in the BOM (manufacturer + MPN). "
                   f'An "Alt MPN" in the BOM is an approved alternative. For any other '
                   f"alternative, contact {designer} for approval first.", 2),
              ""]
    if requests:
        L += ["SPECIAL REQUESTS", "----------------"]
        L += [wrap(r, i) for i, r in enumerate(requests, 1)] + [""]
    L += files_section(gbr, name)
    return "\n".join(L).rstrip("\n") + "\n"


def paste_name(side):
    return {"top": "F_Paste", "bottom": "B_Paste"}.get(side, side)


# ----------------------------- checks -----------------------------
def make_board_alias(pd, stem, name):
    """Give kicad-cli a board FILE already called <name>, instead of renaming its output
    afterwards.

    kicad-cli names every gerber, drill and export after the board file AND stamps that
    name into each gerber's %TF.ProjectId, together with a GUID it derives from the name.
    Renaming the files afterwards therefore leaves the project name inside them, and the
    GUID cannot be regenerated without reimplementing KiCad's derivation. Handing it a
    correctly named board file gets all of that right at the source.

    The copy lives BESIDE the original: same directory, so ${KIPRJMOD} and every
    relative asset still resolve. The .kicad_pro goes with it because kicad-cli pairs the
    project file by matching basename, and without it the board loads with no project.

    -> (board file to export from, cleanup callable)"""
    if name == stem:
        return os.path.join(pd, stem + ".kicad_pcb"), (lambda: None)
    # Everything called <name>.* that exists BEFORE we start is somebody else's and is
    # never touched. Cleanup then removes whatever <name>.* appeared while we ran, which
    # is not just what we copied: kicad-cli writes its own sidecars next to the project
    # it opens (a .kicad_prl), and removing only our two copies left those behind as a
    # stray second project in the board directory.
    pre = set(glob.glob(os.path.join(pd, name + ".*")))
    made = []
    for ext in (".kicad_pcb", ".kicad_pro"):
        src, dst = os.path.join(pd, stem + ext), os.path.join(pd, name + ext)
        if os.path.exists(dst):
            for m in made:
                os.remove(m)
            sys.exit(f"release: refusing to overwrite {dst} -- a real file is already "
                     f"named after [board] name. Remove it or choose another name.")
        if os.path.exists(src):
            shutil.copyfile(src, dst)
            made.append(dst)

    def cleanup():
        for f in set(glob.glob(os.path.join(pd, name + ".*"))) - pre:
            try:
                os.remove(f)
            except OSError:
                pass
    return os.path.join(pd, name + ".kicad_pcb"), cleanup


REQUIRED_GERBERS = ["F_Cu", "B_Cu", "F_Mask", "B_Mask", "Edge_Cuts"]
def run_checks(outdir, res, pos_all, bom):
    problems = []
    have = " ".join(os.listdir(outdir))
    for g in REQUIRED_GERBERS:
        if g not in have:
            problems.append(f"missing gerber layer {g}")
    if not glob.glob(os.path.join(outdir, "*NPTH*")):
        problems.append("missing NPTH drill file")
    if not glob.glob(os.path.join(outdir, "*PTH*")):
        problems.append("missing PTH drill file")
    # pick&place >= BOM: every BOM part that should be placed has a placement
    if res["assembly"]:
        missing = sorted(bom - set(pos_all))
        if missing:
            problems.append(f"{len(missing)} BOM part(s) missing from pick&place: {', '.join(missing[:15])}")
    return problems

# ----------------------------- board identity -----------------------------
# Two things a fab-ready board should carry and nothing else checks: its own NAME on
# the silkscreen, and a logo. Both are trivially forgotten and expensive to discover
# on a delivered panel, and neither shows up in ERC, DRC or the gerber job file.
#
# Opt out per board with [board] skip = ["name", "logo"] -- rarely needed, so a
# release.toml without a [board] section behaves exactly as before.

def _norm(t):
    """Fold a silk string for comparison: case, and every separator we allow the
    designer to have used (-, _, whitespace) or to have split a text item across."""
    return re.sub(r"[^a-z0-9]", "", (t or "").lower())


def silk_texts(pcb):
    """-> {"F": [str], "B": [str]} of GRAPHIC silkscreen text.

    Reference designators and values are deliberately excluded: they are not the
    board's name and including them would make the check pass on almost anything."""
    src = open(pcb).read()
    out = {"F": [], "B": []}
    for m in re.finditer(r'\((gr_text|gr_text_box|fp_text)\s+(?:(user|reference|value)\s+)?"((?:[^"\\]|\\.)*)"', src):
        kind, sub, txt = m.group(1), m.group(2), m.group(3)
        if kind == "fp_text" and sub != "user":        # skip refdes / value
            continue
        # find this node's extent so we read ITS layer, not a later sibling's
        i = m.start(); depth = 0; j = i
        while j < len(src):
            if src[j] == "(": depth += 1
            elif src[j] == ")":
                depth -= 1
                if depth == 0: break
            j += 1
        node = src[i:j + 1]
        lm = re.search(r'\(layer\s+"([FB])\.SilkS"', node)
        if lm:
            # Unescape properly: KiCad writes a multi-line silk item as one string with
            # a literal backslash-n. Left alone, that 'n' folds into the comparison and
            # a name split across two silk LINES stops matching.
            out[lm.group(1)].append(
                txt.replace('\\n', '\n').replace('\\"', '"').replace('\\\\', '\\'))
    return out


def silk_has_name(name, texts):
    """Is `name` present, allowing it to be split across several text items in any
    order? A board legitimately silkscreens "MyModule-12" above "sensor-board"; that reads
    as one name to a human and must count as one here."""
    tgt = _norm(name)
    if not tgt:
        return True
    for t in texts:                                    # whole name in one item
        if tgt in _norm(t):
            return True
    pool = [t for t in texts if _norm(t)]              # or assembled from several
    def rec(rem, avail):
        if not rem:
            return True
        for k, t in enumerate(avail):
            nt = _norm(t)
            if rem.startswith(nt) and rec(rem[len(nt):], avail[:k] + avail[k + 1:]):
                return True
        return False
    return rec(tgt, pool)


def has_logo(pcb):
    """A logo is a footprint whose library or reference says so -- the only portable
    signal, since a logo has no pads, no net and no BOM entry to key on."""
    src = open(pcb).read()
    if re.search(r'\(footprint\s+"[^"]*logo[^"]*"', src, re.I):
        return True
    return bool(re.search(r'\((?:property\s+"Reference"|fp_text\s+reference)\s+"LOGO[^"]*"', src, re.I))


def title_block(path):
    """-> (title, rev) from a .kicad_sch / .kicad_pcb title block; either may be None."""
    tb = title_fields(path)
    return (tb.get("title"), tb.get("rev"))


def title_fields(path):
    """-> {title, rev, date} of the title block; missing fields absent from the dict."""
    m = re.search(r'\(title_block\b(.*?)\n\s*\)', open(path).read(), re.S)
    if not m:
        return {}
    out = {}
    for k in ("title", "rev", "date"):
        f = re.search(r'\(' + k + r'\s+"((?:[^"\\]|\\.)*)"', m.group(1))
        if f:
            out[k] = f.group(1).replace('\\"', '"')
    return out


def stamp_title_date(path, date):
    """Set the title block's date, touching nothing else. -> old value, or None if the
    file has no title block to stamp (we do not invent one -- that is a KiCad edit)."""
    src = open(path).read()
    m = re.search(r'\(title_block\b(.*?)\n(\s*)\)', src, re.S)
    if not m:
        return None
    body, indent = m.group(1), m.group(2)
    dm = re.search(r'\(date\s+"(?:[^"\\]|\\.)*"\)', body)
    if dm:
        old = re.search(r'\(date\s+"((?:[^"\\]|\\.)*)"\)', body).group(1)
        nbody = body[:dm.start()] + f'(date "{date}")' + body[dm.end():]
    else:
        old = ""
        nbody = body + f'\n{indent}\t(date "{date}")'
    out = src[:m.start(1)] + nbody + src[m.end(1):]
    if out != src:
        with open(path, "w") as f:
            f.write(out)
    return old


def split_revision(name):
    """'my-board-x1-2' -> ('my-board-x1', '2');  'foo-v1.2' -> ('foo', '1.2').
    None when the name carries no trailing revision. A separator is required, so a name
    merely ENDING in digits ('X1234') is left alone."""
    m = re.match(r'^(?P<base>.+?)(?:[-_ ]?[vV](?P<v>\d+(?:\.\d+)*)'
                 r'|[-_](?P<n>\d+(?:\.\d+)*))$', name)
    return (m.group("base"), m.group("v") or m.group("n")) if m else None


def board_identity_problems(pcb, sch, cfg, name):
    """-> [str] problems. Cheap, board-only, so it runs before any export."""
    skip = [str(x).strip().lower() for x in (cfg.get("board", {}).get("skip") or [])]
    problems = []
    if "title" not in skip:
        # The title block is what a reader sees on every exported schematic and layout
        # PDF, so it must agree with the name on the deliverables and the silkscreen.
        for path, what in ((sch, "schematic"), (pcb, "layout")):
            title, rev = title_block(path)
            if title is None:
                problems.append(f"{what} has no title block title -- set it to '{name}' "
                                f"(File > Page Settings), or [board] skip = [\"title\"]")
                continue
            if _norm(name) in _norm(title):
                continue
            # A trailing revision may live in the title block's own Revision field
            # instead of being repeated in the title: name 'foo-2' is satisfied by
            # title 'foo' + rev '2'.
            sp = split_revision(name)
            if sp and _norm(sp[0]) and _norm(sp[0]) in _norm(title) \
                    and _norm(rev or "") == _norm(sp[1]):
                continue
            extra = ""
            if sp:
                extra = (f" (or leave the title '{sp[0]}' and set Revision to "
                         f"'{sp[1]}'; it is currently '{rev if rev is not None else ''}')")
            problems.append(f"{what} title block says '{title}' but the board is "
                            f"'{name}' -- set it in File > Page Settings{extra}, or "
                            f"[board] skip = [\"title\"]")
    if "name" not in skip:
        texts = silk_texts(pcb)
        if not (silk_has_name(name, texts["F"]) or silk_has_name(name, texts["B"])):
            found = ", ".join(repr(t) for t in (texts["F"] + texts["B"])[:8]) or "(no silkscreen text)"
            problems.append(f"board name '{name}' is not on either silkscreen -- found: {found}. "
                            f"Add it, set [board] name to what IS silkscreened, or "
                            f"[board] skip = [\"name\"]")
    if "logo" not in skip:
        if not has_logo(pcb):
            problems.append("no logo footprint found (looked for a footprint whose library "
                            "or reference says 'logo') -- add one, or [board] skip = [\"logo\"]")
    return problems


# ----------------------------- main -----------------------------
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("project_dir", help="dir containing the .kicad_pro / .kicad_pcb / .kicad_sch")
    ap.add_argument("--config", default="release.toml")
    ap.add_argument("--spec", default="release_spec.toml", help="committed resolved-spec path (for drift)")
    ap.add_argument("--mode", choices=["build", "drift", "check", "pnp", "bom", "bomfields"], default="build")
    ap.add_argument("--out", help="bom mode: where to write the CSV (default: <project>/BOM_<board>.csv)")
    a = ap.parse_args()

    pd = a.project_dir.rstrip("/")
    pro = glob.glob(f"{pd}/*.kicad_pro")
    if not pro:
        sys.exit(f"release: no .kicad_pro in {pd}")
    stem = os.path.splitext(os.path.basename(pro[0]))[0]     # root sch/pcb share the project name
    pcb, sch = f"{pd}/{stem}.kicad_pcb", f"{pd}/{stem}.kicad_sch"
    cfg_path = os.path.join(pd, a.config)

    # A standalone BOM export, for eyeballing parts before a release. Deliberately
    # ahead of the release.toml requirement below and never gating: the BOM falls out
    # of the schematic alone, and wanting to read it is most likely EARLY, before the
    # fab intent that release.toml holds has been decided at all.
    #
    # Written beside the project rather than into production/, which a release build
    # wipes and regenerates. Same BOM_<board>.csv name the release deliverable uses,
    # because it is the same file: a release does not produce a different BOM.
    if a.mode == "bomfields":
        # The gate: the same BOM as the export, into a temp file, only for its
        # field check. A project without a schematic has no BOM, so nothing can
        # conflict: that passes, rather than making every panel say skip=.
        if not os.path.isfile(sch):
            print(f"[bom] no schematic ({os.path.basename(sch)}), so no BOM fields to check")
            return 0
        fd, tmp = tempfile.mkstemp(suffix=".csv")
        os.close(fd)
        try:
            errors = generate_bom(sch, tmp, False)
            with open(tmp) as f:
                rows = max(0, sum(1 for _ in f) - 1)
        finally:
            os.remove(tmp)
        for e in errors:
            print(f"::error::[bom] {e}")
        print(f"[bom] {rows} line(s): " + (f"{len(errors)} field conflict(s)" if errors
                                          else "every group agrees on its part fields"))
        return 1 if errors else 0

    if a.mode == "bom":
        # A panel or a layout-only project has a .kicad_pro and a .kicad_pcb but no
        # schematic, and a BOM comes from the schematic. Say so, rather than letting
        # kicad-cli's "Failed to load schematic" surface as a Python traceback.
        if not os.path.isfile(sch):
            print(f"::error::[bom] {sch} does not exist, so this project has no BOM to "
                  f"export. A panel or a layout-only project is expected to hit this.")
            return 1
        cfg = load_toml(cfg_path) if os.path.isfile(cfg_path) else {}
        name = str(cfg.get("board", {}).get("name", "")).strip() or stem
        dest = a.out or os.path.join(pd, f"BOM_{name}.csv")
        errors = generate_bom(sch, dest, cfg.get("bom", {}).get("readable_footprints", True))
        for e in errors:
            print(f"::error::[bom] {e}")
        with open(dest) as f:
            rows = max(0, sum(1 for _ in f) - 1)          # minus the header
        # Absolute: this is usually reached through a project wrapper that runs from
        # its own directory, so a relative path here is relative to somewhere the
        # reader is not standing.
        print(f"[bom] {rows} line(s), DNP excluded, grouped by Value+Footprint "
              f"-> {os.path.abspath(dest)}")
        return 1 if errors else 0

    if not os.path.isfile(cfg_path):
        # This used to die on a bare FileNotFoundError traceback. release.toml holds
        # FAB INTENT (finish, stackup strictness, via treatment) -- decisions a human
        # makes, not something we can derive from the board -- so we cannot write a
        # real one. Drop the annotated template beside the project instead: the next
        # step is then "fill this in and rename", not "go find the template".
        here = os.path.dirname(os.path.abspath(__file__))          # pcb_release/scripts
        example = os.path.join(os.path.dirname(here), "release.toml.example")
        dest = os.path.join(pd, "release.toml.example")
        print(f"::error::[release] {cfg_path} does not exist. It declares fabrication "
              f"INTENT (surface finish, soldermask colour, stackup/impedance strictness, "
              f"via treatment) -- a human decision, so CI cannot generate it.")
        if os.path.isfile(dest):
            print(f"::error::[release] fill in {dest} and rename it to {a.config}.")
        elif os.path.isfile(example):
            shutil.copyfile(example, dest)
            print(f"::error::[release] wrote an annotated template to {dest} "
                  f"-- fill it in and rename it to {a.config}.")
        else:
            print(f"::error::[release] template missing too ({example}); "
                  f"copy release.toml.example from pcb_release by hand.")
        return 2
    cfg = load_toml(cfg_path)
    validate_config(cfg)

    # The KiCad project name locates the files; the BOARD name is what goes on the
    # deliverables and the silkscreen. They are usually the same, hence the default.
    name = str(cfg.get("board", {}).get("name", "")).strip() or stem

    if a.mode == "pnp":                 # light early gate: pos >= BOM only (no gerbers)
        work = tempfile.mkdtemp(prefix="pnp_")
        generate_pos(pcb, work)
        bom = bom_refs(sch)
        pos_all, _ = extract_pos(work)
        missing = sorted(bom - set(pos_all))
        for m in missing:
            print(f"::error::[pnp>=bom] {m}: in BOM but missing from pick&place")
        print(f"[pnp>=bom] {len(bom)} BOM parts, {len(pos_all)} placed, {len(missing)} missing")
        return 1 if missing else 0

    # Title block date. RELEASE ONLY: cutting a release is the deliberate, manual act
    # that dates a board, and it is the one path whose PDFs a customer reads. drift and
    # check stay strictly read-only, so a CI push never rewrites a design file.
    #   "auto"          -> stamp today: you are publishing it today, so that is its date
    #   absent / "skip" -> leave it alone and trust whatever is filled in by hand
    if a.mode == "build" and str(cfg.get("board", {}).get("date", "")).strip().lower() == "auto":
        today = datetime.date.today().isoformat()
        for path, what in ((sch, "schematic"), (pcb, "layout")):
            if title_fields(path).get("date") == today:
                continue
            old = stamp_title_date(path, today)
            if old is None:
                print(f"::warning::[release] {what} has no title block -- cannot stamp the date")
            else:
                print(f"::notice::[release] {what} title block date {old or '(empty)'} "
                      f"-> {today} (commit this)")

    ident = board_identity_problems(pcb, sch, cfg, name)
    for pr in ident:
        print(f"::error::[release] {pr}")
    if ident:
        return 1

    outdir = os.path.join(pd, "production") if a.mode == "build" else tempfile.mkdtemp(prefix="release_")
    if a.mode == "build" and os.path.isdir(outdir):     # preserve the previous release, regenerate clean
        stamp = datetime.datetime.now().replace(microsecond=0).isoformat()
        os.rename(outdir, f"{outdir}.bak-{stamp}")

    # pos + BOM -> counts -> resolved sides FIRST, so we can export only the layers
    # the config actually needs (paste per stencil side, fab per assembly side).
    # Export under the BOARD name. build only: drift and check must not write into the
    # project directory. atexit rather than try/finally so the cleanup also runs if an
    # export raises, without wrapping the whole of main in another block.
    export_pcb = pcb
    if a.mode == "build":
        export_pcb, alias_cleanup = make_board_alias(pd, stem, name)
        atexit.register(alias_cleanup)   # runs on exceptions too, not just a clean exit

    generate_pos(export_pcb, outdir)
    bom = bom_refs(sch)
    pos_all, pos_smd = extract_pos(outdir)
    counts = count_assembly(pos_all, pos_smd, bom)
    tent = extract_tenting(pcb)
    res = resolve(cfg, tent, counts)
    copper, blresolve = board_layers(pcb)
    layers = required_layers(cfg, blresolve, copper, res["assembly"], res["stencil"])
    generate_gerbers(export_pcb, outdir, layers)

    gbr = extract_gbrjob(outdir)
    ew = extract_edge_width(outdir)                  # board is cut on the Edge.Cuts centerline
    if ew and isinstance(gbr["size"], dict):         # -> subtract the outline stroke from the bbox
        gbr["size"] = {k: round(v - ew, 3) for k, v in gbr["size"].items()}
    gbr["edge_width"] = ew

    spec = emit_spec(cfg, gbr, tent, counts, res)
    readme = emit_readme(cfg, gbr, tent, counts, res, name)

    for w in res["warn"]:
        print(f"::warning::[release] {w}")

    if a.mode == "drift":
        committed = os.path.join(pd, a.spec)
        if not os.path.isfile(committed):
            # Distinct from "stale": a board that has never been released has no
            # spec yet, and "regenerate" reads like the file merely drifted.
            print(f"::error::[release] {a.spec} does not exist yet -- bootstrap it with "
                  f"a release build, then commit it (it is a reviewed artifact)")
            return 1
        old = open(committed).read()
        if old != spec:
            print(f"::error::[release] {a.spec} is stale -- the board no longer matches the "
                  f"committed spec. Rebuild the release and commit the result.")
            for l in difflib.unified_diff(old.splitlines(), spec.splitlines(),
                                          "committed", "regenerated", lineterm="", n=1):
                print(f"    | {l}")
            return 1
        print("[release] spec up to date")
        return 0

    if a.mode == "build":
        open(os.path.join(pd, a.spec), "w").write(spec)
        open(os.path.join(outdir, "README-manufacturing.txt"), "w").write(readme)  # .txt: opens everywhere
        bom_errors = generate_bom(sch, os.path.join(outdir, f"BOM_{name}.csv"),
                                  cfg.get("bom", {}).get("readable_footprints", True))
    else:
        bom_errors = []

    problems = run_checks(outdir, res, pos_all, bom) + [f"BOM {e}" for e in bom_errors]
    for p in problems:
        print(f"::error::[release] {p}")

    if a.mode == "build" and problems:
        # A zip is what gets sent out. With a failed check there must be none, or
        # the last one made is the one someone sends. production/ stays, to read.
        print(f"::error::[release] not packaged: {len(problems)} check(s) failed. "
              f"Fix them and release again; production/ is left to inspect.")
        return 1

    if a.mode == "build":                               # package production/ -> dated zip in the project dir
        zpath = shutil.make_archive(os.path.join(pd, package_stem("production", name)), "zip", outdir)
        print(f"[release] packaged {os.path.basename(zpath)}  ({len(os.listdir(outdir))} files in production/)")

        # Customer set, from the SAME resolved layer list as the gerbers above --
        # it was never a separable flow (nothing shipped docs without a fab
        # package), and splitting it meant resolving assembly/stencil sides twice.
        cus = cfg.get("customer", {})
        generate_customer(export_pcb, sch, os.path.join(pd, "customer"), name,
                          cus.get("step_exclude_dnp", True),
                          cus.get("render_preset", "follow_pcb_editor"), layers,
                          cus.get("step_exclude_unspecified", True),
                          cus.get("render_rotate", RENDER_ROTATE))
        cdir = os.path.join(pd, "customer")
        zpath = shutil.make_archive(os.path.join(pd, package_stem("customer", name)), "zip", cdir)
        print(f"[release] packaged {os.path.basename(zpath)}  ({len(os.listdir(cdir))} files in customer/)")

    print(f"[release] mode={a.mode}: {len(res['warn'])} warning(s), {len(problems)} error(s)")
    return 1 if problems else 0

if __name__ == "__main__":
    sys.exit(main())
