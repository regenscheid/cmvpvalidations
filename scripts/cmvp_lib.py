"""Shared fetching and parsing for the NIST CSRC CMVP pages.

Used by cmvp_crawl.py (full certificate dataset) and cmvp_pqc.py (ML-DSA / ML-KEM survey).
Only the standard library and curl are needed.
"""
import html, json, re, subprocess, sys, time, urllib.parse

BASE = "https://csrc.nist.gov"
CMVP = BASE + "/projects/cryptographic-module-validation-program"
CMVP_SEARCH = CMVP + "/validated-modules/search"
CMVP_CERT = CMVP + "/certificate/{}"
CMVP_MIP = CMVP + "/modules-in-process/modules-in-process-list"
CAVP_SEARCH = BASE + "/projects/cryptographic-algorithm-validation-program/validation-search"
CAVP_DETAIL = BASE + "/projects/cryptographic-algorithm-validation-program/details?validation={}"
CAVP_BY_REF = CAVP_DETAIL.split("?")[0] + "?source={}&number={}&displayMode=ExpandedAlgorithm"
CAVP_CAPS = BASE + "/csrcservices/public/cavp/RESTApi/ValidationOEAlgorithm/{}"
UA = "cmvpvalidations (+https://github.com/regenscheid/cmvpvalidations)"
STATUSES = ("Active", "Historical", "Revoked")
DELAY = 0.0  # seconds to wait before each network request (cache hits don't wait); set by the crawler


def fetch(url, cache_file, refresh=False, retries=4, check=None):
    """Return the page body, from cache_file when present. `check(body)` may reject a body
    (e.g. a truncated page); rejected bodies are retried and never cached."""
    if cache_file.exists() and not refresh:
        return cache_file.read_text(encoding="utf-8", errors="replace")
    last = None
    for attempt in range(retries):
        time.sleep(DELAY)
        try:
            # csrc.nist.gov resets connections from Python's urllib (TLS fingerprint), so shell out to curl.
            p = subprocess.run(["curl", "-sS", "--fail", "-m", "90", "-A", UA, url],
                               capture_output=True, timeout=120)
            if p.returncode != 0:
                raise RuntimeError(p.stderr.decode("utf-8", "replace").strip() or f"curl exit {p.returncode}")
            body = p.stdout.decode("utf-8", errors="replace")
            if check and not check(body):
                raise RuntimeError("page failed its completeness check")
            cache_file.parent.mkdir(parents=True, exist_ok=True)
            cache_file.write_text(body, encoding="utf-8")
            return body
        except Exception as e:  # noqa: BLE001 - retry on any transport error
            last = e
            time.sleep(2 ** attempt)
    raise RuntimeError(f"failed to fetch {url}: {last}")


def text(fragment):
    s = re.sub(r"<script.*?</script>|<style.*?</style>", " ", fragment, flags=re.S)
    s = re.sub(r"<br\s*/?>", " ", s)
    s = re.sub(r"<[^>]+>", " ", s)
    return re.sub(r"\s+", " ", html.unescape(s)).strip()


def mdy(s):
    m, d, y = (int(x) for x in s.split("/"))
    return (y, m, d)


def iso(s):
    try:
        y, m, d = mdy(s)
        return f"{y:04d}-{m:02d}-{d:02d}"
    except (ValueError, AttributeError):
        return ""


def cf_email(hexstr):
    """Decode a Cloudflare-obfuscated address (data-cfemail): first byte is the XOR key."""
    try:
        b = bytes.fromhex(hexstr)
        return bytes(x ^ b[0] for x in b[1:]).decode("utf-8", "replace")
    except ValueError:
        return ""


# ------------------------------------------------------------ search list ----
def list_certs(standard, status, cache, refresh=False):
    """Rows of the CMVP validated-modules search for one standard and status.
    An empty status means Active on the CSRC site, so callers pass each status explicitly."""
    params = {"SearchMode": "Advanced", "Standard": standard, "CertificateStatus": status, "ValidationYear": "0"}
    page = fetch(CMVP_SEARCH + "?" + urllib.parse.urlencode(params),
                 cache / f"list_{standard}_{status or 'any'}.html", refresh)
    rows = []
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", page, re.S):
        num = re.search(r'certificate/(\d+)"', tr)
        tds = [text(td) for td in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)]
        if num and len(tds) >= 6:
            rows.append({"cert": int(num.group(1)), "vendor": tds[1], "module": tds[2], "type": tds[3],
                         "validation_dates": tds[4].split(), "status": tds[5]})
    total = re.search(r'data-total-records="(\d+)"', page)
    if total and int(total.group(1)) != len(rows):
        print(f"warning: CMVP {standard} {status}: page says {total.group(1)} rows, parsed {len(rows)}", file=sys.stderr)
    return rows


# ------------------------------------------------------- certificate page ----
LIST_FIELDS = {"Security Level Exceptions", "Tested Configuration(s)"}
KNOWN = {  # page label -> record key
    "Module Name": "module", "Standard": "standard", "Status": "status", "Sunset Date": "sunset",
    "Overall Level": "level", "Caveat": "caveat", "Security Level Exceptions": "level_exceptions",
    "Module Type": "type", "Embodiment": "embodiment", "Description": "description",
    "Tested Configuration(s)": "tested_configurations", "Allowed Algorithms": "allowed_algorithms",
    "Non-Approved Algorithms": "non_approved_algorithms", "Entropy": "entropy",
    "Software Versions": "software_versions", "Hardware Versions": "hardware_versions",
    "Firmware Versions": "firmware_versions", "PIV Cert Number": "piv_cert", "Product URL": "product_url",
}


def cert_page_ok(page):
    """A full certificate page has the Details panel and the validation history table."""
    return 'panel-title">Details' in page and "validation-history-table" in page and "</html>" in page


def _panel(page, title):
    m = re.search(rf'<h4 class="panel-title">{re.escape(title)}</h4>\s*</div>\s*<div class="panel-body">(.*?)'
                  r'(?=<div class="panel panel-default">|<div id="footer-pusher">)', page, re.S)
    return m.group(1) if m else ""


def _details_fields(page):
    """label -> raw HTML value for each row of the Details panel (both `row padrow` and plain `row`)."""
    body = _panel(page, "Details")
    fields = {}
    # Field rows are `row padrow`, or a plain `row` whose label is in a <span> (Product URL). Approved
    # algorithm entries are nested plain rows without a span, so they stay inside their field.
    start = r'<div class="row padrow">\s*<div class="col-md-3">|<div class="row">\s*<div class="col-md-3">(?=\s*<span>)'
    for m in re.finditer(rf'(?:{start})(.*?)</div>\s*<div class="col-md-9"[^>]*>', body, re.S):
        label = text(m.group(1))
        if not label or label in fields:
            continue
        # value runs until the next Details row label
        nxt = re.search(start, body[m.end():])
        fields[label] = body[m.end(): m.end() + nxt.start()] if nxt else body[m.end():]
    return fields


def _approved(fragment):
    """Approved-algorithm entries: {algorithm, cavp_cert, cavp_id[, cavp_ref]}.

    FIPS 140-3 pages list one CAVP validation per row and link it by validation id. FIPS 140-2 pages
    use a table whose rows can cite several CAVP certificates, linked by source and number
    (`details?source=AES&number=4030`, `source=A&number=884`); those entries carry
    `cavp_ref` ("AES:4030") and get their validation id later, from data/cavp_refs.json."""
    if 'id="fips-algo-table"' in fragment:
        return _approved_table(fragment)
    out = []
    for row in re.finditer(
        r'<div class="col-md-3">([^<]+)</div>\s*<div class="col-md-4">\s*'
        r'(?:<a href="[^"]*validation=(\d+)">([^<]+)</a>|([^<]*))', fragment):
        out.append({"algorithm": html.unescape(row.group(1)).strip(),
                    "cavp_cert": (row.group(3) or row.group(4) or "").strip(),
                    "cavp_id": row.group(2) or ""})
    return out


# Algorithm words that precede "Cert. #N" in 140-2 note text, mapped to the CAVP source of legacy numbers.
NOTE_SOURCES = [
    (r"Triple[-\s]*DES|TDES|TDEA|3DES", "TDES"), (r"ECDSA", "ECDSA"), (r"DSA(?:/SHA-1)?", "DSA"),
    (r"AES", "AES"), (r"HMAC", "HMAC"), (r"SHA-3", "SHA-3"), (r"SHS|SHA-1|SHA-2", "SHS"), (r"RSA", "RSA"),
    (r"DRBG", "DRBG"), (r"RNG", "RNG"), (r"CVL", "Component"), (r"KAS(?:-SSC)?", "KAS"), (r"KDF", "KDF"),
]
# "Cert." is sometimes typed "Cert," (#2813: "AES Cert, #3543"), so either punctuation is accepted.
_NOTE_REF = re.compile(r"(?:\b(" + "|".join(p for p, _ in NOTE_SOURCES) + r")\s+)?Certs?[.,]?\s*"
                       r"((?:#\s*[AC]?\d+\b(?:\s*(?:,|&|\band\b)\s*)*)+)", re.I)


def note_refs(note):
    """CAVP certificates named in note text, as (label, "SOURCE:NUMBER") pairs. ACVP numbers carry their
    source ("C755"); legacy numbers count only after an algorithm word ("AES Cert. #5907"), since a bare
    "Certs. #31 and #51" does not say which list they belong to."""
    out = []
    for m in _NOTE_REF.finditer(note):
        word = m.group(1)
        src = next((s for p, s in NOTE_SOURCES if word and re.fullmatch(p, word, re.I)), None)
        for pre, num in re.findall(r"#\s*([AC]?)(\d+)", m.group(2)):
            ref = (f"{pre.upper()}{num}", f"{pre.upper()}:{num}") if pre else (f"{src} {num}", f"{src}:{num}") if src else None
            if ref and ref not in out:
                out.append(ref)
    for pre, num in re.findall(r"#\s*([AC])(\d+)\b", note, re.I):  # "#C222" on its own is unambiguous
        ref = (f"{pre.upper()}{num}", f"{pre.upper()}:{num}")
        if ref not in out:
            out.append(ref)
    return out


# Malformed CSRC rows: a date (#1992 "02/06/14:") or a caveat fragment (#3866 "key establishment
# methodology provides…") in the algorithm column, or an algorithm with its certificate text spilled
# into the same cell and the second cell empty (#3575 "KTS(AES Cert. #C409; key establishment…").
_DATE_CELL = re.compile(r"^\d{1,2}/\d{1,2}/\d{2,4}:?$")
_FRAGMENT_CELL = re.compile(r"^[a-z]\S*(?:\s+\S+){3,}$")
_CUT_CELL = re.compile(r"^([A-Za-z][\w-]*)\s*\(([^()]*)$")
_SPILLED_CELL = re.compile(r"^([A-Za-z][\w-]*(?:[ -][\w-]+)*?)\s*\(\s*(.*\bCerts?[.,].*?)\)?$")


# FIPS 140-1/140-2 tables are typed by hand: one row can name several algorithms ("Triple-DES MAC;
# DSA/SHA-1", "HMAC-SHA-1 and HMAC-SHA-256") and names vary in spacing and spelling. Spelling variants
# map to the name CSRC itself uses most; synonyms (DSS, HMAC-SHS, DSA/SHS) are left as written.
NAME_ALIASES = {
    "HMAC SHA-1": "HMAC-SHA-1", "HMAC/SHA-1": "HMAC-SHA-1", "ShA-1": "SHA-1", "Triple-SHA-1": "SHA-1",
    "Triple DES": "Triple-DES", "Triples-DES": "Triple-DES", "TDES": "Triple-DES", "Triple-DES-MAC": "Triple-DES MAC",
    "AES CCM": "AES-CCM", "AES CMAC": "AES-CMAC", "AES GMAC": "AES-GMAC", "KAS SSC": "KAS-SSC", "DSA/SHA": "DSA/SHA-1",
    # CAVP's older names for the SHA-2 sizes
    **{f"{p}SHA-{n}": f"{p}SHA2-{n}" for p in ("", "HMAC-") for n in ("224", "256", "384", "512")},
}


def table_names(name):
    """The algorithms a FIPS 140-1/140-2 table row names, each in its usual spelling."""
    out, parts, depth, start = [], [], 0, 0
    for m in re.finditer(r"[()]|\s*[;,]\s*|\s+and\s+|:\s+(?=[A-Z])", name):  # separators outside parentheses
        tok = m.group(0)
        if tok in "()":
            depth += 1 if tok == "(" else -1
        elif depth == 0:
            parts.append(name[start:m.start()]); start = m.end()
    parts.append(name[start:])
    for part in parts:
        part = re.sub(r"([-/])\s+", r"\1", part).strip(" ,;:")
        part = NAME_ALIASES.get(part, part)
        if part and part not in out:
            out.append(part)
    return out or [name]


def _approved_table(fragment):
    out = []
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", fragment, re.S):
        tds = re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)
        if len(tds) < 2 or not text(tds[0]):
            continue
        alg = text(tds[0])
        if _DATE_CELL.match(alg) or _FRAGMENT_CELL.match(alg):
            continue  # no algorithm named: its certificates can't be attributed
        spilled = _SPILLED_CELL.match(alg) if not text(tds[1]) else None
        if spilled:
            name, note = spilled.group(1).strip(), spilled.group(2).strip()
            # "SHS(Certs. #3720, #3721": the cell's own name is the algorithm word legacy numbers need
            cited = note_refs(note) if re.match(r"\w+\s+Certs?\b", note) else note_refs(f"{name} {note}")
            out += [{"algorithm": name, "cavp_cert": c, "cavp_id": "", "cavp_ref": r, "note": note,
                     "from_note": True, "spilled": True} for c, r in cited]
            continue
        cut = _CUT_CELL.match(alg) if not text(tds[1]) else None
        if cut:  # "CKG(vendor affirmed", "ENT(P": the cell ends before its closing parenthesis (#2927, #3252)
            out.append({"algorithm": cut.group(1), "cavp_cert": cut.group(2).strip(), "cavp_id": ""})
            continue
        links = re.findall(r'<a href="[^"]*details\?source=([^&"]+)&(?:amp;)?number=([^"&]+)"[^>]*>([^<]*)</a>', tds[1])
        if not links:  # "vendor affirmed", "AES Cert. #5907 and HMAC Cert. #3889; key establishment ...", ...
            note = text(tds[1])
            cited = note_refs(note)
            if cited:  # the row rests on other validations named only in its text
                out += [{"algorithm": alg, "cavp_cert": c, "cavp_id": "", "cavp_ref": r, "note": note, "from_note": True}
                        for c, r in cited]
            elif not note or note.lower() == "vendor affirmed":
                out.append({"algorithm": alg, "cavp_cert": note, "cavp_id": ""})
            else:
                out.append({"algorithm": alg, "cavp_cert": "", "cavp_id": "", "note": note})
            continue
        for src, num, label in links:
            src, num, label = html.unescape(src), html.unescape(num), label.strip()
            # Legacy certificates are numbered per algorithm ("AES 4030"); ACVP ones carry a prefix ("A884").
            cert = f"{src} {label}" if label.isdigit() else label
            out.append({"algorithm": alg, "cavp_cert": cert, "cavp_id": "", "cavp_ref": f"{src}:{num}"})
        extra = text(re.sub(r"<a [^>]*>.*?</a>", "", tds[1], flags=re.S))
        extra = re.sub(r"^Certs?\.\s*|#|,?\s*\band\b|,", " ", extra).strip()
        if extra:
            out[-1]["note"] = extra
    # A spilled row usually repeats a proper row of the same table (#3575): keep it only if it adds a citation.
    proper = {(e["algorithm"], e.get("cavp_ref")) for e in out if not e.get("spilled")}
    out = [{k: v for k, v in e.items() if k != "spilled"} for e in out
           if not (e.get("spilled") and (e["algorithm"], e.get("cavp_ref")) in proper)]
    return [dict(e, algorithm=n) for e in out for n in table_names(e["algorithm"])]


_PHONE_LIKE = re.compile(r"(\d[\s.()+-]*){7,}")


def _vendor(page):
    body = _panel(page, "Vendor")
    head, _, contacts_html = body.partition('<div style="font-size: 0.9em;">')
    # The name is a link only when CSRC has the vendor's website. Look for it above the contacts, whose
    # Cloudflare-obfuscated email links would otherwise be taken as the name ("[email protected]", #5259).
    name = re.search(r"<a [^>]*href=\"([^\"]*)\"[^>]*>(.*?)</a>", head, re.S)
    if name and "__cf_email__" in name.group(0):
        name = None
    address = [text(a) for a in re.findall(r'<span class="indent">(.*?)</span>', head, re.S)]
    contacts = []
    for block in re.findall(r"<span>\s*(.*?)</span>\s*(?=<span>|</div>)", contacts_html, re.S):
        # Only the contact's name. Phone and fax numbers are left out of the public dataset, and emails
        # (Cloudflare-obfuscated on CSRC) are not decoded into it.
        first = re.split(r"<br\s*/?>", block)[0]
        who = text(first)
        # A few pages list a bare number (#376) or only an email (#301) as a contact: no name to keep.
        if who and not _PHONE_LIKE.search(who) and "__cf_email__" not in first:
            contacts.append({"name": who})
    return {"name": text(name.group(2)) if name else text(head.split("<br")[0]),
            "website": name.group(1) if name else "", "address": address, "contacts": contacts}


def _files(page):
    return [{"label": text(lbl), "url": BASE + urllib.parse.quote(href) if href.startswith("/") else href}
            for href, lbl in re.findall(r'<a href="([^"]+)"[^>]*>(.*?)</a>', _panel(page, "Related Files"), re.S)]


def _history(page):
    hist = re.search(r'id="validation-history-table".*?</table>', page, re.S)
    rows = []
    for tr in re.findall(r"<tr>(.*?)</tr>", hist.group(0) if hist else "", re.S):
        tds = [text(td) for td in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)]
        if len(tds) >= 3:
            rows.append({"date": tds[0], "type": tds[1], "lab": tds[2]})
    return rows


def cert_record_key(rec):
    """What the search list shows for a certificate; a change means the page should be refetched."""
    return (rec.get("status", ""), sorted(rec.get("validation_dates", [])))


def parse_cert(num, page):
    fields = _details_fields(page)
    rec = {"cert": num, "url": CMVP_CERT.format(num)}
    other = {}
    for label, raw in fields.items():
        if label == "Approved Algorithms":
            continue
        key = KNOWN.get(label)
        if label in LIST_FIELDS:
            val = [text(li) for li in re.findall(r"<li[^>]*>(.*?)</li>", raw, re.S)] or ([text(raw)] if text(raw) else [])
        elif label == "Product URL":
            href = re.search(r'href="([^"]+)"', raw)
            val = href.group(1) if href else text(raw)
        else:
            val = text(raw)
        if key:
            rec[key] = val
        else:
            other[label] = val
    for k in KNOWN.values():
        rec.setdefault(k, [] if k in ("level_exceptions", "tested_configurations") else "")
    rec["standard"] = rec["standard"].replace("FIPS ", "")
    rec["approved"] = _approved(fields.get("Approved Algorithms", ""))
    v = _vendor(page)
    rec["vendor"] = v["name"]
    rec["vendor_info"] = v
    rec["files"] = _files(page)
    rec["history"] = _history(page)
    dates = [h["date"] for h in rec["history"] if re.fullmatch(r"\d+/\d+/\d+", h["date"])]
    rec["first_validated"] = min(dates, key=mdy) if dates else ""
    rec["last_updated"] = max(dates, key=mdy) if dates else ""
    rec["labs"] = "; ".join(sorted({h["lab"] for h in rec["history"] if h["lab"]}))
    sp = next((f["url"] for f in rec["files"] if f["label"].lower() == "security policy"), "")
    rec["security_policy"] = sp
    rec["other_fields"] = other
    rec["other_text"] = " ".join([rec["allowed_algorithms"], rec["non_approved_algorithms"]]).strip()
    # A few CSRC pages render only part of the Details panel (no module name, vendor or history).
    rec["sparse"] = not (rec["module"] and rec["vendor"] and rec["history"])
    return rec


# ------------------------------------------------------ CAVP validation ----
CAVP_EXPANDED = CAVP_DETAIL + "&displayMode=ExpandedAlgorithm"


def cavp_page_ok(page):
    return "publications-table" in page and 'id="product-name"' in page


def _li_lines(fragment):
    """Nested <ul><li> lists as indented lines ("  " per level), text only."""
    from html.parser import HTMLParser

    class P(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=True)
            self.depth, self.lines, self.buf = 0, [], None

        def flush(self):
            if self.buf is not None:
                t = re.sub(r"\s+", " ", "".join(self.buf)).strip()
                if t:
                    self.lines.append("  " * max(self.depth - 1, 0) + t)
            self.buf = None

        def handle_starttag(self, tag, attrs):
            if tag == "ul":
                self.flush(); self.depth += 1
            elif tag == "li":
                self.flush(); self.buf = []

        def handle_endtag(self, tag):
            if tag == "ul":
                self.flush(); self.depth -= 1
            elif tag == "li":
                self.flush()

        def handle_data(self, data):
            if self.buf is not None:
                self.buf.append(data)

    p = P(); p.feed(fragment); p.flush()
    return p.lines


def _cavp_field(page, label):
    m = re.search(rf'<div class="col-md-2">{re.escape(label)}</div>\s*<div class="col-md-10"[^>]*>(.*?)</div>', page, re.S)
    return m.group(1) if m else ""


def parse_cavp(cavp_id, page):
    """One CAVP validation (expanded view): implementation, vendor, and per-OE algorithm capabilities."""
    name = re.search(r'<a href="details\?product=(\d+)" id="product-name">(.*?)</a>', page, re.S)
    cert = re.search(r'<h4 style="display: inline-block">\s*<a href="details\?validation=\d+">([^<]+)</a>', page)
    first = re.search(r"First Validated:\s*([\d/]+)", page)
    vend = re.search(r'<div class="col-md-1">Vendor</div>\s*<div class="col-md-5">(.*?)</div>', page, re.S)
    vhtml = vend.group(1) if vend else ""
    vlink = re.search(r'<a href="([^"]*)">(.*?)</a>', vhtml, re.S)
    table = re.search(r'<table class="table table-condensed table-bordered publications-table">.*?<tbody>(.*?)</tbody>',
                      page, re.S)
    oes, oe_idx, algos = [], {}, []
    for tr in re.findall(r"<tr>(.*?)</tr>", table.group(1) if table else "", re.S):
        tds = re.findall(r"<td>(.*?)</td>", tr, re.S)
        if len(tds) < 2:
            continue
        oe_name = text(re.split(r"<ul|<a ", tds[0], maxsplit=1)[0])
        details = _li_lines(tds[0])
        key = (oe_name, tuple(details))
        if key not in oe_idx:
            oe_idx[key] = len(oes)
            oes.append({"name": oe_name, "details": details})
        alg = re.search(r'<a href="Validation-Notes#([^"]*)">\s*<b>(.*?)</b>', tds[1], re.S)
        caps = re.search(r'<ul class="list[^"]*">.*</ul>', tds[1], re.S)
        # Legacy names carry a trailing colon on CSRC ("DSA KeyGen (FIPS186-2):"); other pages cite them without.
        entry = {"algorithm": (text(alg.group(2)) if alg else text(tds[1])[:80]).rstrip(": "),
                 "oe": oe_idx[key], "capabilities": _li_lines(caps.group(0)) if caps else []}
        cap_id = re.search(r"ShowCaps\((\d+)\)", tds[1])
        if cap_id and not caps:  # collapsed view: capabilities load per row from the REST API
            entry["cap_id"] = cap_id.group(1)
        algos.append(entry)
    return {
        "cavp_id": str(cavp_id),
        "cavp_cert": cert.group(1).strip() if cert else "",
        "url": CAVP_DETAIL.format(cavp_id),
        "implementation": text(name.group(2)) if name else "",
        "product_id": name.group(1) if name else "",
        "description": text(_cavp_field(page, "Description")),
        "version": text(_cavp_field(page, "Version")),
        "type": text(_cavp_field(page, "Type")),
        "first_validated": first.group(1) if first else "",
        "vendor": text(vlink.group(2)) if vlink else text(vhtml.split("<br")[0]),
        "vendor_website": vlink.group(1) if vlink else "",
        "oes": oes,
        "algorithms": algos,
    }


def cavp_id_of(page):
    """The validation id of a CAVP details page (also when it was requested by source and number)."""
    m = re.search(r'<h4 style="display: inline-block">\s*<a href="details\?validation=(\d+)">', page)
    return m.group(1) if m else ""


def parse_cavp_collapsed(cavp_id, page, get_caps):
    """Fallback for validations whose expanded view times out on CSRC: parse the default view and
    fill each algorithm's capabilities from the per-row REST endpoint (`get_caps(cap_id)` -> JSON
    body). OE details are not available this way."""
    rec = parse_cavp(cavp_id, page)
    for a in rec["algorithms"]:
        cap_id = a.pop("cap_id", None)
        if cap_id:
            a["capabilities"] = _li_lines(json.loads(get_caps(cap_id)))
    rec["partial"] = "collapsed view; operating-environment details unavailable"
    return rec


def vendor_key(v):
    """A vendor name reduced for comparison: "Red Hat®, Inc." and "Red Hat, LLC" both give "redhat"."""
    name = (v.get("name", "") if isinstance(v, dict) else v or "").lower()
    name = re.sub(r"\b(inc|llc|ltd|limited|corp|corporation|co|company|ag|gmbh|plc|sa|bv|oy|ab)\b\.?", "", name)
    return re.sub(r"[^a-z0-9]", "", name)



# Words too common in company names to identify one ("Advanced Micro Devices" vs "Micro Focus").
_VENDOR_NOISE = {
    "inc", "llc", "ltd", "limited", "corp", "corporation", "company", "co", "plc", "gmbh", "ag", "sa", "bv", "the", "and", "of",
    "technologies", "technology", "networks", "networking", "systems", "solutions", "security", "software", "international",
    "group", "holdings", "semiconductor", "semiconductors", "electronics", "communications", "labs", "america", "usa",
    "enterprise", "advanced", "micro", "devices", "digital", "global", "secure", "crypto", "data", "information", "national",
    "general", "united", "american", "development", "products", "services",
}


def same_vendor(a, b):
    """Whether two vendor names are one company, allowing renames that keep a distinctive word
    ("HPE Juniper Networking" and "Juniper Networks, Inc.")."""
    if vendor_key(a) == vendor_key(b):
        return True
    words = lambda v: {w for w in re.findall(r"[a-z0-9]+", (v or "").lower()) if len(w) >= 3 and w not in _VENDOR_NOISE}
    return bool(words(a) & words(b))

# --------------------------------------------------------- entropy (ESV) ----
ESV = CMVP + "/entropy-validations"
ESV_SEARCH = ESV + "/search?searchMode=validation&ipp=250&page={}"
ESV_CERT = ESV + "/certificate/{}"


def list_esv(cache, refresh=False):
    """Rows of the ESV certificate search, every page: number, vendor, implementation, latest date."""
    rows, page_no = {}, 1
    while True:
        page = fetch(ESV_SEARCH.format(page_no), cache / "esv" / f"list_{page_no}.html", refresh)
        got = 0
        for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", page, re.S):
            num = re.search(r'entropy-validations/certificate/(\d+)"', tr)
            tds = [text(td) for td in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)]
            if num and len(tds) >= 4:
                rows[int(num.group(1))] = {"esv": int(num.group(1)), "vendor": tds[0], "implementation": tds[1],
                                           "date": tds[3]}
                got += 1
        total = re.search(r"Showing \d+ through (\d+) of (\d+) matching", text(page))
        if not got or not total or int(total.group(1)) >= int(total.group(2)):
            return [rows[k] for k in sorted(rows)]
        page_no += 1


def esv_page_ok(page):
    return 'panel-title">Details' in page and "Entropy Certificate #E" in page and "</html>" in page


def parse_esv(num, page):
    """One ESV certificate: the entropy source, its operating environments and the CAVP certificates of
    its vetted conditioning components."""
    f = _details_fields(page)
    val = lambda k: text(f.get(k, "").split("<table")[0])  # the last field runs into the OE table
    table = re.search(r'Operating Environments</th>.*?<tbody>(.*?)</tbody>', page, re.S)
    entries = []
    for tr in re.findall(r"<tr>(.*?)</tr>", table.group(1) if table else "", re.S):
        tds = re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)
        if len(tds) < 3:
            continue
        props = {}
        for part in re.split(r"<br\s*/?>", tds[0]):
            k, _, v = text(part).partition(":")
            if v.strip():
                props[k.strip()] = v.strip()
        cond = []
        for li in re.findall(r"<li>(.*?)</li>", tds[2], re.S):
            a = re.search(r'validation=(\d+)"[^>]*>([^<]+)</a>', li)
            rest = text(re.sub(r"<a [^>]*>.*?</a>", "", li, flags=re.S)).strip("() ")
            if a:
                cond.append({"cavp_cert": a.group(2).strip(), "cavp_id": a.group(1), "algorithm": rest})
            elif text(li):
                cond.append({"cavp_cert": "", "cavp_id": "", "algorithm": text(li)})
        entries.append({"bits_per_output": props.get("Bits of Entropy per Output", ""),
                        "output_bits": props.get("Output Size in Bits", ""),
                        "oes": [text(li) for li in re.findall(r"<li>(.*?)</li>", tds[1], re.S)],
                        "conditioning": cond})
    hist = re.search(r'id="validation-history-table".*?</table>', page, re.S)
    history = []
    for tr in re.findall(r"<tr>(.*?)</tr>", hist.group(0) if hist else "", re.S):
        tds = [text(td) for td in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)]
        if len(tds) >= 2:
            history.append({"date": tds[0], "lab": tds[1]})
    vendor = _vendor(page)
    return {
        "esv": num, "cert": f"E{num}", "url": ESV_CERT.format(num),
        "implementation": val("Implementation Name"), "standard": val("Standard"),
        "description": val("Description"), "version": val("Version"),
        "noise_source": val("Noise Source Classification"), "reuse": val("Reuse Status"),
        "entries": entries, "vendor": vendor["name"], "vendor_info": vendor,
        "files": _files(page), "history": history,
        "first": history[0]["date"] if history else "", "last": history[-1]["date"] if history else "",
        "labs": sorted({h["lab"] for h in history if h["lab"]}),
    }
