"""Isolated deterministic simple-document rules and simple-v1 evidence.

Raw rows exist only in the disposable parser. The parent accepts geometry,
allowlisted cues and the sole signer index, never extracted text or identities.
"""
from collections import Counter
import io
import json
import math
import os
import re
import subprocess
import sys
import time

import pdfplumber

from . import placement as legacy

LABELS = {'signature': 'SIGNATURE', 'by': 'SIGNATURE', 'name': 'NAME', 'printed name': 'NAME',
          'title': 'TITLE', 'its': 'TITLE', 'company': 'COMPANY', 'date': 'DATE'}
CLOSING = re.compile(r'^(sincerely|regards|best regards|kind regards|yours sincerely|yours truly),?$', re.I)
CAPTION = re.compile(
    r'^(witness(?:es|ed|\(es\))?(?: by| signature)?|(?:signed )?in the presence of|'
    r'attest(ed)?( by)?|attestation|notary( public)?|countersignature|approved[ -]by|signature of witness)\s*:?$',
    re.I,
)
COPY = re.compile(r'^(cc|bcc|copy to)\s*:', re.I)
THREAD = re.compile(r'^(>|on .+ wrote:|[- ]*original message[- ]*|[- ]*forwarded message[- ]*)', re.I)
FILLED_IDENTITY = re.compile(r'(name|printed name|company)\s*:\s*(.+)', re.I)
RULES = {'simple_lone_line', 'simple_generic_block', 'simple_closing'}
EPS = 0.00001  # PDF decimal arithmetic, not a geometric tolerance.


def normalized(value):
    return ' '.join(value.casefold().split())


def label(text):
    return LABELS.get(normalized(text).rstrip(':').strip())


def between(value, low, high):
    return low - EPS <= value <= high + EPS


def intersects(a, b, clearance=2):
    return (min(a[2], b[2]) - max(a[0], b[0]) > -clearance + EPS
            and min(a[3], b[3]) - max(a[1], b[1]) > -clearance + EPS)


def margin_row(row, height):
    return row['rect'][3] <= 36 or row['rect'][1] >= height - 36


def extract_pages(pdf, deadline):
    pages = []
    with pdfplumber.open(io.BytesIO(pdf)) as doc:
        if not 1 <= len(doc.pages) <= 500:
            raise ValueError('parse_limit')
        for page in doc.pages:
            if time.monotonic() >= deadline:
                raise TimeoutError
            if (page.rotation or (page.cropbox and tuple(page.cropbox) != tuple(page.mediabox))
                    or page.bbox[:2] != (0, 0)):
                raise ValueError('unsupported_layout')
            if len(page.chars) > legacy.MAX_CHARS or len(page.edges) > legacy.MAX_EDGES:
                raise ValueError('parse_limit')
            legacy.check_annotations(page)
            words = page.extract_words()
            if len(words) > legacy.MAX_WORDS:
                raise ValueError('parse_limit')
            lines = [legacy.Line(page.page_number, e['x0'], e['x1'], e['bottom'], 'drawn')
                     for e in page.edges if abs(e['bottom']-e['top']) < 1.5 and e['x1']-e['x0'] >= 50]
            for word in words:
                match = re.search(r'_{8,}', word['text'])
                if match:
                    unit = (word['x1']-word['x0']) / len(word['text'])
                    lines.append(legacy.Line(page.page_number, word['x0']+unit*match.start(), word['x0']+unit*match.end(), word['bottom']-2, 'underscores'))
            unique = []
            for line in sorted(lines, key=lambda v: (v.y, v.x0)):
                if not any(abs(line.y-prior.y) < 3 and abs(line.x0-prior.x0) < 6 for prior in unique):
                    unique.append(line)
                    if len(unique) > 200:
                        raise ValueError('parse_limit')
            # Underscores are the blank, not text occupying it. Keep every other mark.
            rows = legacy.text_rows([w for w in words if not re.fullmatch(r'_{8,}', w['text'])])
            marks = [[c['x0'], c['top'], c['x1'], c['bottom']] for c in page.chars
                     if c['text'].strip() and not (c['text'] == '_' and any(
                         l.kind == 'underscores' and abs(c['bottom']-2-l.y) < EPS
                         and c['x0'] >= l.x0-EPS and c['x1'] <= l.x1+EPS for l in unique))]
            marks += [[c['x0'], c['top'], c['x1'], c['bottom']] for c in [*page.curves, *page.images, *page.rects]]
            marks += [[e['x0'], e['top'], e['x1'], e['bottom']] for e in page.edges
                      if not (abs(e['bottom']-e['top']) < 1.5 and e['x1']-e['x0'] >= 50)]
            vertical = [e for e in page.edges if abs(e['x1']-e['x0']) < 1.5 and e['bottom']-e['top'] > 2]
            table_lines = [l for l in unique if any(
                abs(e['x0']-x) <= 2+EPS and e['top']-2 <= l.y <= e['bottom']+2
                for e in vertical for x in (l.x0, l.x1))]
            marks += [[l.x0, l.y, l.x1, l.y] for l in table_lines]
            unique = [l for l in unique if l not in table_lines]
            pages.append(dict(number=page.page_number, size=[page.width, page.height], rows=rows,
                              lines=unique, marks=marks, vertical=vertical))
    running = Counter(text for page in pages for text in {
        normalized(row['text']) for row in page['rows'] if margin_row(row, page['size'][1])
    })
    for page in pages:
        w, h = page['size']
        # Check association against all rows, including page numbers and running text.
        retained = []
        for line in page['lines']:
            if decorative_rule(line, page['rows'], w, h):
                page['marks'].append([line.x0, line.y, line.x1, line.y])
            else:
                retained.append(line)
        page['lines'] = retained
        page['rows'] = [row for row in page['rows'] if not (
            margin_row(row, h) and (legacy.PAGE_NUMBER.fullmatch(row['text'])
                                   or running[normalized(row['text'])] == len(pages) > 1))]
    return pages


def associated_rows(line, rows):
    matches = []
    for row in rows:
        x0, top, x1, bottom = row['rect']
        inline = between(line.x0-x1, 0, 26) and abs(bottom-line.y) <= 5+EPS
        below = between(top-line.y, 0, 16) and abs(x0-line.x0) <= 12+EPS
        if inline or below:
            matches.append(row)
    return matches


def association(line, rows):
    matches = associated_rows(line, rows)
    if len(matches) != 1:
        return None, bool(matches)
    row = matches[0]
    return label(row['text']), True


SIGNING_TOKEN = re.compile(r'\b(?:sign|signs|signed|signing|signature|signatures|signatory|signatories|countersign\w*'
                           r'|witness\w*|accept(?:ed|ance)?|agree(?:d|ment)?|acknowledg\w*|approv\w*|initials?'
                           r'|notar\w*|attest\w*|behalf|execut\w*|authori[sz]\w*|representatives?|duly'
                           r'|(?:' + legacy.ROLE_HEAD + r')s?)\b', re.I)


def signing_caption(value):
    # Fail-closed: any row that could caption a signing blank keeps the rule in play.
    # Checks the raw row, the punctuation-stripped row and each identity part, and
    # rejects signing tokens, role heads or party-role words anywhere in the row.
    raw = value.strip()
    core = re.sub(r'^[\s()\[\]{}<>"\'*.,;:_\-–—]+|[\s()\[\]{}<>"\'*.,;:_\-–—]+$', '', raw)
    if raw.endswith(':') or SIGNING_TOKEN.search(raw):
        return True
    words = {w.lower() for w in re.findall(r"[A-Za-z][A-Za-z'\-]*", raw)}
    if words & {w.lower() for w in legacy.PARTY_ROLE_WORDS}:
        return True
    parts = {raw, core} | {p.strip(' ()[]') for p in legacy.IDENTITY_SPLIT.split(core) if p.strip(' ()[]')}
    for part in parts:
        if (legacy.person_text(part) or legacy.company_text(part) or legacy.party_role_text(part) or label(part)
                or legacy.identity_label(part, legacy.PARTY_ROLE_WORDS) or CAPTION.fullmatch(part)
                or legacy.LABEL.match(part)):
            return True
    return False


def decorative_rule(line, rows, width, height):
    if line.kind != 'drawn' or line.x1 - line.x0 < .60 * width - EPS:
        return False
    # Measure to the nearest edge of each far-side row. A crossing row has
    # a negative distance and keeps the rule in play.
    if line.y <= .10 * height + EPS:
        far_side = [(row, line.y - row['rect'][3]) for row in rows if row['rect'][1] < line.y - EPS]
        near_side = ((row, row['rect'][1] - line.y) for row in rows)
    elif line.y >= .85 * height - EPS:
        far_side = [(row, row['rect'][1] - line.y) for row in rows if row['rect'][3] > line.y + EPS]
        near_side = ((row, line.y - row['rect'][3]) for row in rows)
    else:
        return False
    if not far_side or association(line, rows)[1]:
        return False
    for row, distance in far_side:
        value = row['text']
        if not between(distance, 0, 60) or signing_caption(value):
            # Role, block wording, captions and labels beyond a rule mean a signing blank, not a footer.
            return False
        # Running footer text sits in the outer margin or directly under its rule; prose
        # resuming farther below a footer rule keeps the rule in play (letterheads above a
        # header rule are exempt: body text cannot resume above the header).
        if line.y > .10 * height + EPS and not margin_row(row, height) and distance > 12 + EPS:
            return False
    for row, distance in near_side:
        if margin_row(row, height):
            continue
        if between(distance, 0, 60):
            return False
        # A caption farther from the rule can still introduce a competing blank.
        if between(distance, 60, 90) and row['text'].rstrip().endswith(':'):
            return False
    return True


def in_identity_band(line, row):
    _, top, _, bottom = row['rect']
    return between(line.y-bottom, 0, 90) or between(top-line.y, 0, 40) or top <= line.y <= bottom


def identity_conflict(line, rows, signer):
    for row in rows:
        if not in_identity_band(line, row):
            continue
        value = row['text'].strip()
        if label(value) or CLOSING.fullmatch(value):
            continue
        # Filled generic companions retain their values in the identity check.
        filled = FILLED_IDENTITY.fullmatch(value)
        if filled:
            expected = signer.get('company', '') if filled[1].casefold() == 'company' else signer['name']
            if normalized(filled[2]) != normalized(expected):
                return True
            continue
        name = legacy.person_text(value)
        if (name and normalized(name) != normalized(signer['name'])):
            return True
        if legacy.company_text(value) and normalized(value) != normalized(signer.get('company', '')):
            return True
        if legacy.party_role_text(value):
            return True
    return False


def closing_block_conflict(block, signer):
    signer_name = normalized(signer['name'])
    signer_company = normalized(signer.get('company') or '')
    for row in block:
        value = row['text'].strip()
        if legacy.party_role_text(value):
            return True
        filled = FILLED_IDENTITY.fullmatch(value)
        company_label = bool(filled and filled[1].casefold() == 'company')
        company = filled[2] if company_label else value
        if signer_company and legacy.company_text(company) and normalized(company) != signer_company:
            return True
        if normalized(value) == signer_name:
            continue
        if filled and not company_label:
            if normalized(filled[2]) != signer_name:
                return True
            continue
        value = re.sub(r'^prepared\s+by\b', 'By', value, flags=re.I)
        value = re.sub(r'^(?:company|title|its)\s*:\s*', '', value, flags=re.I)
        if any((name := legacy.person_text(part)) and normalized(name) != signer_name
               for part in legacy.identity_parts(value)):
            return True
    return False


def rectangle(line, cue):
    signature = cue == 'SIGNATURE'
    height = 18 if signature else 13
    return [line.x0, line.y-height-(0 if signature else 1),
            min(line.x1-line.x0, 220) if signature else line.x1-line.x0, height]


def right_side_date(line, signature):
    return between(line.x0 - signature.x1, 12, 60) and abs(line.y - signature.y) <= 12 + EPS


def safe_fields(selected, page, signer, rule, *, signer_block=()):
    fields, boxes = [], []
    w, h = page['size']
    identity_rows = [row for row in page['rows'] if row not in signer_block]
    for line, cue in selected:
        if identity_conflict(line, identity_rows, signer):
            return None
        if cue == 'SIGNATURE' and not between(line.x1-line.x0, 80, 300):
            return None
        if cue != 'SIGNATURE' and line.x1-line.x0 < 50-EPS:
            return None
        if line.x0 < 36-EPS or line.x1 > w-36+EPS or not between(line.y, 36, h-36):
            return None
        # Reject ink crossing any portion of the source blank, including the
        # unused tail of a signature line wider than the native field.
        if any(r['rect'][0] < line.x1-EPS and r['rect'][2] > line.x0+EPS
               and r['rect'][1] < line.y-EPS < r['rect'][3] for r in page['rows']):
            return None
        x, y, width, height = rectangle(line, cue)
        box = [x, y, x+width, y+height]
        if y < 36-EPS or box[3] > h-36+EPS:
            return None
        if any(intersects(box, r['rect']) for r in page['rows']) or any(intersects(box, m) for m in page['marks']):
            return None
        if any(intersects(box, prior) for prior in boxes):
            return None
        if any(abs(e['x0']-xend) <= 2+EPS and e['top']-2 <= line.y <= e['bottom']+2
               for e in page['vertical'] for xend in (line.x0, line.x1)):
            return None
        boxes.append(box)
        fields.append(dict(page=line.page, cue=cue, line=[line.x0, line.y, line.x1],
                           line_kind=line.kind, page_size=page['size'], signer_index=0, rule=rule))
    return dict(rule=rule, fields=fields)


def parse(pdf, signer, deadline):
    pages = extract_pages(pdf, deadline)
    populated = [p for p in pages if p['rows']]
    if not populated:
        return None
    page = populated[-1]
    rows, w, h = page['rows'], *page['size']
    all_rows = [r for p in pages for r in p['rows']]
    if any(CAPTION.fullmatch(r['text']) or COPY.match(r['text']) or THREAD.match(r['text']) for r in all_rows):
        return None
    lines = [l for p in pages for l in p['lines']]
    if len(lines) > 40 or any(l.page != page['number'] for l in lines):
        return None
    closings = [(p, r) for p in pages for r in p['rows'] if CLOSING.fullmatch(r['text'])]
    if closings:
        if len(closings) != 1 or closings[0][0] is not page:
            return None
        closing = closings[0][1]
        following = sorted([r for r in rows if r['rect'][1] >= closing['rect'][3]], key=lambda r: (r['rect'][1], r['rect'][0]))
        if not following:
            return None
        name = following[0]
        if normalized(name['text']) != normalized(signer['name']):
            return None
        if not between(name['rect'][1]-closing['rect'][3], 32, 90) or abs(name['rect'][0]-closing['rect'][0]) > 12+EPS:
            return None
        x, baseline = name['rect'][0], name['rect'][1]-6
        signer_block = [name]
        for row in following[1:4]:
            left, top, _, _ = row['rect']
            _, prior_top, _, prior_bottom = signer_block[-1]['rect']
            if top < prior_bottom - EPS or top - prior_top > 20 + EPS or abs(left - x) > 12 + EPS:
                break
            signer_block.append(row)
        if closing_block_conflict(signer_block, signer):
            return None
        sig = legacy.Line(page['number'], x, x+min(220, w-36-x), baseline, 'closing_gap')
        in_gap = [l for l in lines if closing['rect'][3] <= l.y <= name['rect'][1]]
        if len(in_gap) > 1:
            return None
        if in_gap:
            sig = in_gap[0]
            if abs(sig.x0-x) > 12+EPS:
                return None
        selected = [(sig, 'SIGNATURE')]
        remainder = [l for l in lines if l not in in_gap]
        if len(remainder) > 1:
            return None
        if remainder:
            date = remainder[0]
            block_bottom = signer_block[-1]['rect'][3]
            left_aligned = abs(date.x0 - sig.x0) <= 12 + EPS and date.y - sig.y <= 180 + EPS
            if date.y <= block_bottom or not left_aligned:
                return None
            date_labels = associated_rows(date, rows)
            if len(date_labels) != 1 or label(date_labels[0]['text']) != 'DATE':
                return None
            date_label = date_labels[0]
            if any(row is not date_label and row not in signer_block and (
                in_identity_band(date, row) or (row['rect'][3] > block_bottom + EPS and row['rect'][1] < date.y - EPS)
            ) for row in rows):
                return None
            selected.append((date, 'DATE'))
        return safe_fields(selected, page, signer, 'simple_closing', signer_block=signer_block)
    labelled = [(l, *association(l, rows)) for l in lines]
    signatures = [l for l, cue, associated in labelled if cue == 'SIGNATURE']
    if signatures:
        if len(signatures) != 1 or signatures[0].y < .35*h-EPS or any(cue is None for l, cue, associated in labelled):
            return None
        cues = [cue for l, cue, associated in labelled]
        if Counter(label(r['text']) for r in rows if label(r['text'])) != Counter(cues):
            return None
        if len(set(cues)) != len(cues):
            return None
        sig = signatures[0]
        selected = [(l, cue) for l, cue, associated in labelled]
        vertical = []
        for l, cue in selected:
            if cue == 'DATE' and right_side_date(l, sig):
                continue
            if abs(l.x0-sig.x0) > 12+EPS:
                return None
            vertical.append((l.y, cue))
        # Filled companions count as rows but never create fields.
        for row in rows:
            filled = re.fullmatch(r'(name|printed name|title|its|company|date)\s*:\s*(.+)', row['text'], re.I)
            if filled and sig.y-5 <= row['rect'][3] <= sig.y+180+EPS:
                cue = LABELS[filled[1].casefold()]
                if cue in cues:
                    return None
                cues.append(cue)
                if cue == 'NAME' and normalized(filled[2]) != normalized(signer['name']):
                    return None
                vertical.append((row['rect'][3], cue))
        vertical.sort()
        if vertical[-1][0]-vertical[0][0] > 180+EPS or any(not between(b[0]-a[0], 18, 40) for a, b in zip(vertical, vertical[1:])):
            return None
        selected.sort(key=lambda item: (item[0].y, item[0].x0))
        return safe_fields(selected, page, signer, 'simple_generic_block')
    if len(labelled) != 1:
        return None
    line, cue, associated = labelled[0]
    if associated or line.y < .45*h-EPS or any(r['rect'][1] >= line.y for r in rows):
        return None
    if not rows or line.y-max(r['rect'][3] for r in rows) < 32-EPS:
        return None
    return safe_fields([(line, 'SIGNATURE')], page, signer, 'simple_lone_line')


def bounded_parse(pdf, signers, deadline):
    budget = min(legacy.seconds('PLACEMENT_PARSE_SECONDS', 3, 8), deadline-time.monotonic())
    if budget <= 0 or not legacy.PARSE_SLOTS.acquire(blocking=False):
        raise TimeoutError
    try:
        with subprocess.Popen([sys.executable, '-m', 'dealroom_sign.simple_placement_worker', str(budget)],
                              cwd=legacy.WORKER_CWD, env=legacy.WORKER_ENV, stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as worker:
            try:
                raw, _ = worker.communicate(json.dumps(signers).encode()+b'\n'+pdf, timeout=budget)
            except subprocess.TimeoutExpired:
                worker.kill()
                worker.communicate()
                raise TimeoutError from None
        if worker.returncode or len(raw) > 65536:
            return None
        return json.loads(raw)
    finally:
        legacy.PARSE_SLOTS.release()


def field(evidence, email):
    x0, baseline, x1 = evidence['line']
    cue = evidence['cue']
    line = legacy.Line(evidence['page'], x0, x1, baseline, evidence['line_kind'])
    x, y, w, h = rectangle(line, cue)
    pw, ph = evidence['page_size']
    return dict(signer=email, type='TEXT' if cue in {'TITLE', 'COMPANY'} else cue,
                **({'kind': cue} if cue in {'TITLE', 'COMPANY'} else {}), page=evidence['page'],
                x=round(100*x/pw, 6), y=round(100*y/ph, 6), w=round(100*w/pw, 6), h=round(100*h/ph, 6),
                confidence='high', evidence={k: v for k, v in evidence.items() if k != 'page'})


def validate_result(result, signers):
    try:
        if (result.get('placement_schema') != 'simple-v1' or len(signers) != 1
                or result.get('status') != 'placed' or result.get('reason_code') not in RULES
                or result.get('method') != 'rules' or result.get('model') != {'attempted': False, 'outcome': 'not_needed'}):
            return False
        fields = result['fields']
        if not isinstance(fields, list) or not 1 <= len(fields) <= 5:
            return False
        cues, boxes, pages = [], [], set()
        for f in fields:
            e = f['evidence']
            if (set(e) != {'cue', 'line', 'line_kind', 'page_size', 'signer_index', 'rule'}
                    or e['rule'] != result['reason_code'] or e['cue'] not in set(LABELS.values())
                    or type(e['signer_index']) is not int or e['signer_index'] != 0
                    or e['line_kind'] not in {'drawn', 'underscores', 'closing_gap'}
                    or type(f['page']) is not int or not 1 <= f['page'] <= 500):
                return False
            if len(e['line']) != 3 or len(e['page_size']) != 2:
                return False
            if not all(type(v) in (int, float) and math.isfinite(v) for v in [*e['line'], *e['page_size'], *(f[k] for k in ('x', 'y', 'w', 'h'))]):
                return False
            x0, baseline, x1 = e['line']
            pw, ph = e['page_size']
            cue = e['cue']
            if (min(pw, ph) <= 0 or x0 < 36-EPS or x1 > pw-36+EPS
                    or not between(x1-x0, 80 if cue == 'SIGNATURE' else 50, 300 if cue == 'SIGNATURE' else pw)
                    or not between(baseline, 36, ph-36)):
                return False
            if e['line_kind'] == 'closing_gap' and (e['rule'] != 'simple_closing' or cue != 'SIGNATURE'):
                return False
            if e['rule'] == 'simple_lone_line' and (cue != 'SIGNATURE' or baseline < .45*ph-EPS):
                return False
            if e['rule'] == 'simple_closing' and cue not in {'SIGNATURE', 'DATE'}:
                return False
            expected = field(dict(e, page=f['page']), signers[0]['email'])
            if f != expected:
                return False
            if min(f['x'], f['y']) < 0 or min(f['w'], f['h']) <= 0 or f['x']+f['w'] > 100 or f['y']+f['h'] > 100:
                return False
            x, y, w, h = rectangle(legacy.Line(f['page'], x0, x1, baseline, e['line_kind']), cue)
            box = [x, y, x+w, y+h]
            if y < 36-EPS or any(intersects(box, prior) for prior in boxes):
                return False
            boxes.append(box)
            pages.add((f['page'], pw, ph))
            cues.append(cue)
        return len(pages) == 1 and len(cues) == len(set(cues)) and cues.count('SIGNATURE') == 1
    except (KeyError, TypeError, ValueError, ZeroDivisionError, OverflowError):
        return False


def to_native_fields(result, email):
    native = []
    for f in result['fields']:
        if f['signer'] != email:
            continue
        row = dict(type=f['type'], page=f['page'], positionX=f['x'], positionY=f['y'], width=f['w'], height=f['h'], identifier=0)
        if f['type'] == 'SIGNATURE':
            row['fieldMeta'] = {'type': 'signature', 'fontSize': 18}
        elif f['type'] == 'DATE':
            row['fieldMeta'] = {'type': 'date', 'fontSize': 10}
        native.append(row)
    return native


def fallback(pdf, signers, original, deadline):
    if os.environ.get('PLACEMENT_SIMPLE_ENABLED') != '1':
        return original
    try:
        answer = bounded_parse(pdf, signers, deadline)
        if not answer or time.monotonic() >= deadline:
            return original
        result = dict(original, status='placed', reason='', reason_code=answer['rule'], placement_schema='simple-v1', assignments=[],
                      fields=[field(e, signers[0]['email']) for e in answer['fields']])
        return result if validate_result(result, signers) else original
    except (TimeoutError, OSError, ValueError, KeyError, TypeError, OverflowError, ZeroDivisionError):
        return original
