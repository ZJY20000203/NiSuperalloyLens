"""Evidence-aware V2 normalizers (no I/O or legacy data dependencies)."""

import math
import re
from html import unescape

NORMALIZATION_VERSION = "ni-superalloy-v2.1"

# Standard atomic weights (rounded); enough for the alloying/trace elements in V2.
_ATOMIC_WEIGHT = {
    "H": 1.008, "B": 10.81, "C": 12.011, "N": 14.007, "O": 15.999, "Al": 26.982,
    "Si": 28.085, "P": 30.974, "S": 32.06, "Ti": 47.867, "V": 50.942, "Cr": 51.996,
    "Mn": 54.938, "Fe": 55.845, "Co": 58.933, "Ni": 58.693, "Cu": 63.546, "Zn": 65.38,
    "Zr": 91.224, "Nb": 92.906, "Mo": 95.95, "Ru": 101.07, "Rh": 102.91, "Pd": 106.42,
    "Ag": 107.87, "Hf": 178.49, "Ta": 180.95, "W": 183.84, "Re": 186.21, "Os": 190.23,
    "Ir": 192.22, "Pt": 195.08, "Au": 196.97, "Pb": 207.2, "Y": 88.906, "La": 138.91,
    "Ce": 140.12, "Gd": 157.25, "Sb": 121.76, "Sn": 118.71, "Bi": 208.98,
}
_ELEMENTS = _ATOMIC_WEIGHT.keys() | set(
    "Li Be F Na Mg Cl K Ca Sc Ga Ge As Se Br Rb Sr Tc Cd In Te I Cs Ba Pr Nd Pm Sm "
    "Eu Tb Dy Ho Er Tm Yb Lu Hg Tl Th U".split()
)
_COMPOSITION_UNITS = {
    "wt%": {"wt%", "wt.%", "wtpercent", "weight%", "wt-%", "%wt", "mass%"},
    "at%": {"at%", "at.%", "atomic%", "at-%", "%at", "atom%"},
    "ppm": {"ppm", "wtppm", "wt-ppm", "massppm"},
    "ppb": {"ppb", "wtppb", "wt-ppb", "massppb"},
}
_STEPS = {
    "solution_treatment": "solution|solution treatment|solution treated|solutioning",
    "aging": "ageing|age|aged",
    "homogenization": "homogenisation|homogenized|homogenised",
    "annealing": "anneal|annealed",
    "hip": "hot isostatic pressing|hot isostatic",
    "forging": "forged", "rolling": "rolled", "sintering": "sintered",
    "melting": "melt|vacuum arc melting",
    "am_build": "am build|additive manufacturing|lpbf|slm|ded|ebm|printing",
    "quenching": "quench|quenched", "other": "",
}
_STEP_ALIAS = {alias: key for key, aliases in _STEPS.items()
               for alias in {key.replace("_", " "), *aliases.split("|")} if alias}
_PROPERTY_ALIAS = {
    "uts": "UTS", "ultimate tensile strength": "UTS", "tensile strength": "UTS",
    "ys": "YS", "yield strength": "YS", "0.2% yield strength": "YS", "proof stress": "YS",
    "el": "El", "elongation": "El", "elongation to fracture": "El", "elongation at break": "El",
}
_CATEGORY = {"experimental", "computational", "combined", "review", "unclear"}
_STRUCTURE = {"FCC", "BCC", "BCC+FCC", "other", "unclear"}
_NUMBER = r"[+\-−]?(?:\d{1,3}(?:,\d{3})+(?:\.\d*)?|\d+(?:\.\d*)?|\.\d+)(?:[eE][+\-−]?\d+)?"
_PRINTED_NUMBER = re.compile(rf"(?<![\w.]){_NUMBER}(?![\d.])")
_BALANCE = r"(?:bal(?:ance)?\.?|rem\.?|remainder|rest)"
_RUPTURE = re.compile(r"\b(?:ruptur\w*|failure|creep life|t[_ -]?r)\b", re.I)
_CREEP_RATE = re.compile(r"\b(?:creep|secondary|minimum|steady[ -]state)\b.*\brate\b|\brate\b.*\bcreep\b", re.I)
_RT = re.compile(r"\b(?:rt|room[ -]temperature|ambient(?: temperature)?)\b", re.I)
_TAG = re.compile(r"</?[A-Za-z][^>]*>")
_SECONDARY = re.compile(r"\b(?:prior|previous|earlier) (?:stud(?:y|ies)|work|reports?)\b|"
                        r"\b(?:values?|results?|data) (?:from|in) the literature\b", re.I)
_PAGE_CLAIM = re.compile(r"\b(?:p\.\s*\d|pp\.\s*\d|pages?\b)", re.I)


def _text(value):
    return value.strip() if isinstance(value, str) else ""


def _note(value, limit):
    text = _text(value)
    return "" if _PAGE_CLAIM.search(text) else text[:limit]


def _visible(text):
    return " ".join(unescape(_TAG.sub(" ", text)).split())


def _evidence(value, source):
    quote = _visible(_text(value))
    if quote and "[Excerpt gap]" not in quote and quote in source:
        return quote
    return ""


def _result_evidence(value, source):
    quote = _evidence(value, source)
    return "" if _SECONDARY.search(quote) else quote


def _number(value):
    if isinstance(value, str):
        value = value.strip()
        if not re.fullmatch(_NUMBER, value):
            return None
        value = value.replace(",", "").replace("−", "-")
    elif type(value) not in (int, float):
        return None
    try:
        number = float(value)
    except (ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _mentions(value, evidence):
    return value in (_number(match[0]) for match in _PRINTED_NUMBER.finditer(evidence))


def _unit(value):
    return re.sub(r"\s+", "", _text(value)).lower()


def _items(data):
    return (entry for entry in data if isinstance(entry, dict)) if isinstance(data, list) else ()


def _temp(text):
    m = re.fullmatch(rf"({_NUMBER})\s*(?:°\s*|deg\s*)?(K|C|Celsius|Kelvin|℃)", text, re.I)
    if not m:
        return None
    value = _number(m[1])
    if value is None:
        return None
    return round(value - 273.15, 8) if m[2].lower() in {"k", "kelvin"} else value


def _property(item, source):
    quote = _result_evidence(item.get("evidence"), source)
    label = _text(item.get("property")).lower()
    unit = _text(item.get("unit"))
    scale = _unit(unit)
    prop = _PROPERTY_ALIAS.get(label)
    if re.search(r"\bhardness\b", label):
        prop = "hardness"
    value = _number(item.get("value"))
    if not quote or prop is None or value is None or not _mentions(value, quote):
        return None
    if prop in {"UTS", "YS"}:
        factor = {"mpa": 1, "gpa": 1000, "kpa": 0.001, "pa": 1e-6}.get(scale)
        if factor is None:
            return None
        value, unit = value * factor, "MPa"
        if not math.isfinite(value):
            return None
    elif prop == "El":
        if scale not in {"%", "percent"} or re.search(r"\breduction of area\b", quote, re.I):
            return None
        unit = "%"
    elif not re.fullmatch(r"(?:hv|hbw?|hr[abc]|hk)(?:\d+(?:\.\d+)?)?|[mg]pa", scale):
        return None

    temp_text = _evidence(item.get("test_temperature_text"), quote)
    temp = _temp(temp_text)
    if temp is None and _RT.search(temp_text):
        temp_class = "RT"
    elif temp is None:
        temp_class = "unspecified"
    elif 15 <= temp <= 35:
        temp_class = "RT"
    else:
        temp_class = "elevated" if temp > 35 else "subambient"
    test_type = _text(item.get("test_type")).lower()
    return {
        "property": prop, "value": value, "unit": unit,
        "test_temperature_C": temp, "test_temperature_text": temp_text,
        "temperature_class": temp_class,
        "alloy_variant": _text(item.get("alloy_variant")),
        "test_type": test_type if test_type in {"tensile", "compression", "hardness"} else "other",
        "strain_rate": _text(item.get("strain_rate")), "atmosphere": _text(item.get("atmosphere")),
        "evidence": quote,
    }


def _creep(item, source):
    quote = _result_evidence(item.get("evidence"), source)
    rupture = _number(item.get("rupture_time_h"))
    rate = _number(item.get("min_creep_rate_per_h"))
    if not _RUPTURE.search(quote):
        rupture = None
    if not _CREEP_RATE.search(quote):
        rate = None
    if not quote or (rupture is None and rate is None):
        return None
    return {
        "alloy_variant": _text(item.get("alloy_variant")),
        "test_temperature_C": _number(item.get("test_temperature_C")),
        "stress_MPa": _number(item.get("stress_MPa")), "pressure_MPa": _number(item.get("pressure_MPa")),
        "rupture_time_h": rupture, "min_creep_rate_per_h": rate,
        "elongation_pct": _number(item.get("elongation_pct")),
        "atmosphere": _text(item.get("atmosphere")), "evidence": quote,
    }


def _processing(item, source):
    quote = _result_evidence(item.get("evidence"), source)
    if not quote:
        return None
    step = _STEP_ALIAS.get(_text(item.get("step")).lower().replace("_", " ").replace("-", " "), "other")
    temp = _number(item.get("temperature_C"))
    time = _number(item.get("time_h"))
    pressure = _number(item.get("pressure_MPa"))
    detail = _note(item.get("detail"), 300)
    if step == "other" and all(value is None for value in (temp, time, pressure)) and not detail:
        return None
    return {
        "step": step, "temperature_C": temp, "time_h": time,
        "cooling": _text(item.get("cooling")), "atmosphere": _text(item.get("atmosphere")),
        "pressure_MPa": pressure, "detail": detail, "evidence": quote,
    }


def _composition(rows, source):
    reported, notes = [], []
    entries = {}
    conflicts = set()
    balances = {}
    bases = set()
    unresolved = False
    for entry in _items(rows):
        quote = _result_evidence(entry.get("evidence"), source)
        element = _text(entry.get("element"))
        if not quote or not element:
            unresolved = True
            continue
        if element not in _ELEMENTS:
            unresolved = True
            notes.append("Ambiguous element/combined-alloy entry omitted; the balance was not computed.")
            continue
        if not re.search(rf"\b{element}\b", quote):
            unresolved = True
            continue
        raw, unit = entry.get("value"), _text(entry.get("unit"))
        as_balance = bool(re.fullmatch(_BALANCE, _text(raw), re.I)
                          or (raw is None and re.fullmatch(_BALANCE, unit, re.I)))
        basis = next((name for name, aliases in _COMPOSITION_UNITS.items() if _unit(unit) in aliases), None)
        separators = r"[ \t:;=()|,–-]*"
        balance_for_element = rf"(?:\b{element}\b{separators}(?:as\s+|is\s+)?{_BALANCE}\b|\b{_BALANCE}{separators}(?:is\s+|of\s+)?{element}\b)"
        if as_balance and not re.search(balance_for_element, quote, re.I):
            unresolved = True
            continue
        value = _number(raw)
        if value is not None and (value < 0 or not _mentions(value, quote)):
            unresolved = True
            continue
        reported.append({"element": element, "value": raw if value is not None else (_text(raw) or None),
                         "unit": unit, "evidence": quote})
        if basis:
            bases.add(basis)
        if as_balance:
            if element in balances and balances[element] != basis:
                unresolved = True
            balances[element] = basis
        elif value is None or basis is None:
            unresolved = True
            notes.append(f"{element}: non-scalar, missing, or unknown-unit entry not converted.")
        elif element in entries and entries[element] != (value, basis):
            conflicts.add(element)
        else:
            entries[element] = (value, basis)

    for element in sorted(conflicts | (entries.keys() & balances.keys())):
        unresolved = True
        notes.append(f"{element}: conflicting entries; no value selected.")
        entries.pop(element, None)
    ni_basis = "balance_stated" if "Ni" in balances else "absent"
    values, derived = {}, {}
    if "at%" in bases:
        atomic = {element: value for element, (value, basis) in entries.items() if basis == "at%"}
        atomic_total = sum(atomic.values())
        if len(bases) == 1 and not unresolved and atomic and len(balances) == 1 and atomic_total < 100:
            element = next(iter(balances))
            if balances[element] in {None, "at%"}:
                atomic[element] = 100 - atomic_total
                derived[element] = atomic[element]
                atomic_total = 100
        if (len(bases) == 1 and not unresolved and (not balances or derived)
                and abs(atomic_total - 100) <= 0.2 and atomic.keys() <= _ATOMIC_WEIGHT.keys()):
            mass = {element: value * _ATOMIC_WEIGHT[element] for element, value in atomic.items()}
            mass_total = sum(mass.values())
            values = {element: value / mass_total * 100 for element, value in mass.items()}
            derived = {element: values[element] for element in derived}
            notes.append("Atomic percent converted with standard atomic weights.")
        else:
            derived.clear()
            unresolved = True
            notes.append("Atomic percentages were not converted: complete, consistent composition required.")
    for element, (value, basis) in entries.items():
        if basis in {"wt%", "ppm", "ppb"}:
            values[element] = value / {"wt%": 1, "ppm": 1e4, "ppb": 1e7}[basis]
            if basis != "wt%":
                notes.append(f"{element}: {basis} converted to wt% by mass.")
    if sum(values.values()) > 130:
        notes.append("Composition exceeds 130 wt%; no merged composition was accepted.")
        values, derived = {}, {}
        unresolved = True
    if values and "at%" not in bases and not unresolved and len(balances) == 1:
        element = next(iter(balances))
        total_before_balance = sum(values.values())
        if balances[element] == "wt%" or (balances[element] is None and "wt%" in bases):
            if total_before_balance < 100:
                derived[element] = 100 - total_before_balance
                values[element] = derived[element]
    if derived:
        element, concentration = next(iter(derived.items()))
        notes.append(f"{element}: {concentration:.8g} wt% calculated from the explicitly stated balance.")
    if balances.keys() - derived.keys():
        unresolved = True
        notes.append("Explicit balance could not be calculated unambiguously.")
    if ni_basis == "absent" and "Ni" in entries:
        ni_basis = "reported"
    known = [value for element, value in values.items() if element not in derived]
    total = sum(values.values()) if values else None
    if total is None:
        closure = "not_applicable"
    elif total > 103:
        closure = "over"
    elif unresolved or total < 97:
        closure = "open_partial"
    else:
        closure = "closed"
    return {
        "composition_reported": reported, "elements_wt": {element: round(value, 8) for element, value in values.items()},
        "composition_basis": (next(iter(bases)) if len(bases) == 1 else "mixed" if bases else "unknown"),
        "sum_reported_wt": round(sum(known), 8) if known else None,
        "ni_derived_wt": round(derived["Ni"], 8) if "Ni" in derived else None,
        "sum_total_wt": round(total, 8) if total is not None else None,
        "ni_basis": ni_basis, "closure_status": closure,
        "composition_notes": list(dict.fromkeys(notes)),
    }


def normalize(data, excerpt):
    """Normalize the four groups; accept evidence only from the model's input."""
    source = _visible(excerpt)
    category = _text(data.get("category")).lower()
    review = category == "review"
    category_evidence = _evidence(data.get("category_evidence"), source)
    structure = _text(data.get("crystal_structure"))
    structure = structure.lower() if structure.lower() in {"other", "unclear"} else structure.upper().replace(" ", "")
    if structure == "FCC+BCC":
        structure = "BCC+FCC"
    structure_evidence = "" if review else _result_evidence(data.get("crystal_structure_evidence"), source)
    composition = _composition([] if review else data.get("composition"), source)
    composition_source = _text(data.get("composition_source")).lower()
    if not composition["composition_reported"] or composition_source not in {"table", "text", "figure"}:
        composition_source = "none"
    paper = {
        "alloy_name": _evidence(data.get("alloy_name"), source),
        "category": category if category_evidence and category in _CATEGORY else "unclear",
        "category_evidence": category_evidence if category in _CATEGORY else "",
        "crystal_structure": structure if structure_evidence and structure in _STRUCTURE else "unclear",
        "crystal_structure_evidence": structure_evidence if structure in _STRUCTURE else "",
        "composition_source": composition_source,
        "composition_note": "" if review else _note(data.get("composition_note"), 300),
        "notes": _note(data.get("notes"), 400),
        **composition,
    }
    if review:
        return {"paper": paper, "properties": [], "creep": [], "processing": []}
    props = [row for item in _items(data.get("properties")) if (row := _property(item, source))]
    tensile = [row for row in props if row["property"] != "hardness"]
    hardness = [row for row in props if row["property"] == "hardness"][:3]
    return {
        "paper": paper, "properties": (tensile + hardness)[:12],
        "creep": [row for item in _items(data.get("creep")) if (row := _creep(item, source))][:20],
        "processing": [row for item in _items(data.get("processing")) if (row := _processing(item, source))][:15],
    }
