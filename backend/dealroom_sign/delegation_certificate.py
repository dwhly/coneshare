"""The Dealroom delegation certificate (EDD amendment 1 §3.1): Send's own record of the delegated signatures on a
request, built from Send's journal only (each op's immutable `plan`, `decision` and `review`, and the SHA-256 of the
bytes just staged). Nothing here reads Sign's rendered PDF text, and nothing is read back from the certificate.

The visual copy is plain text in labelled cells (`drawString`, never markup), so a display name can only ever appear
as the value of its own cell. The machine copy is canonical JSON, embedded as `delegation.json`. Same rows, same bytes."""
import hashlib
import io
import json
import unicodedata
from pathlib import Path

from reportlab.lib.pagesizes import letter
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen import canvas

FONT = 'DejaVuSans'
FONT_FILE = Path(__file__).resolve().parent / 'fonts' / 'DejaVuSans.ttf'
SENTENCE = ('This certificate is the record of delegated signatures on this request. '
            'Text in other documents, including names, does not establish delegation.')
SIZE, LEADING, LEFT, LABEL_W, VALUE_X, VALUE_W, TOP, BOTTOM = 9, 12, 54, 150, 210, 348, 738, 54
SIGNIN = {'tailscale': 'Board sign-in (Tailscale)', 'cloudflare': 'Board sign-in (Cloudflare Access)'}


def clean(value):
    """NFC with control characters (newlines included) stripped."""
    return ''.join(ch for ch in unicodedata.normalize('NFC', str(value if value is not None else ''))
                   if unicodedata.category(ch)[0] != 'C')


def _font():
    if FONT not in pdfmetrics.getRegisteredFontNames():
        pdfmetrics.registerFont(TTFont(FONT, str(FONT_FILE)))
    return pdfmetrics.getFont(FONT)


def visible(text):
    """What the visual copy draws: characters the font has no glyph for become U+XXXX (the JSON keeps the original)."""
    glyphs = _font().face.charToGlyph
    return ''.join(ch if ord(ch) in glyphs else f'U+{ord(ch):04X}' for ch in text)


def wrap(text, width):
    """Lines no wider than `width`: break at whitespace first; a token wider than the cell is split by character."""
    lines, current = [], ''
    fits = lambda s: pdfmetrics.stringWidth(s, FONT, SIZE) <= width
    for token in text.split(' '):
        candidate = token if not current else current + ' ' + token
        if fits(candidate):
            current = candidate
            continue
        if current:
            lines.append(current)
            current = ''
        while not fits(token):
            cut = next(i for i in range(len(token), 0, -1) if fits(token[:i]) or i == 1)
            lines.append(token[:cut])
            token = token[cut:]
        current = token
    return lines + [current] if current or not lines else lines


def _hash(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()).hexdigest()


def build_data(workflow, hashes):
    """The certificate's content from Send's records. `hashes`: {'sealed_pdf': [(item, sha)], 'certificate': sha, 'audit': sha}.
    None when no operation on the request was signed."""
    from .models import DelegatedSigning, SignatureRequest
    ops = list(DelegatedSigning.objects.filter(access__workflow=workflow, state='signed').select_related('access'))
    if not ops:
        return None
    order = {(r.get('email') or '').lower(): i for i, r in enumerate(workflow.recipients)}
    ops.sort(key=lambda op: (order.get((op.access.email or '').lower(), len(order)), op.created_at, str(op.pk)))
    row = SignatureRequest.objects.filter(workflow=workflow).first()
    slots = []
    for op in ops:
        plan, base, decision = op.plan, op.plan['attestation_base'], op.decision
        slots.append({
            'principal_name': clean(plan['principal']), 'principal_email': clean(plan.get('principal_email')),
            'delegate_name': clean(plan['delegate']), 'delegate_email': clean(base['delegate_email']),
            'delegate_signin': SIGNIN.get(plan.get('via'), 'Board sign-in'),
            'grant': {k: clean(v) for k, v in (decision.get('grant_snapshot') or {}).items()},
            'decided_at': clean(decision.get('decided_at')), 'disclosure_hash': clean(op.review.get('disclosure_hash')),
            'consented_at': clean(op.review.get('consented_at')), 'pages_viewed': [int(p) for p in op.review.get('pages_viewed', [])],
            'client_ip': clean(op.client_ip), 'client_user_agent': clean(op.client_ua),
            'native_recipient_id': clean(plan['recipient']), 'completion_audit_id': clean(op.completion_audit_id),
            'completion_audit_at': clean(op.completion_audit_at),
            'marks': [{'text': clean(m['text']), 'page': m['page'], 'box': [float(v) for v in m['box']]} for m in plan['marks']]})
    return {'v': 1, 'request_id': str(row.pk) if row else '', 'title': clean(workflow.title), 'workflow_id': str(workflow.pk),
            'source_sha256': workflow.source_sha256,
            'sealed_pdf': [{'item': clean(i), 'sha256': s} for i, s in hashes['sealed_pdf']],
            'sign_certificate_sha256': hashes['certificate'], 'sign_audit_sha256': hashes['audit'],
            'completed_at': max(s['completion_audit_at'] for s in slots), 'slots': slots, 'statement': SENTENCE}


def canonical(data):
    return json.dumps(data, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode('utf-8')


def _rows(data):
    rows = [('Request', data['request_id']), ('Title', data['title']), ('Document as sent (SHA-256)', data['source_sha256'])]
    rows += [(f"Sealed PDF {n + 1} (SHA-256)", f"{x['sha256']} (item {x['item']})") for n, x in enumerate(data['sealed_pdf'])]
    rows += [('Sign certificate (SHA-256)', data['sign_certificate_sha256']), ('Sign audit log (SHA-256)', data['sign_audit_sha256'])]
    for n, s in enumerate(data['slots'], 1):
        g = s['grant']
        rows += [(f'Slot {n}', ''), ('Principal', f"{s['principal_name']} <{s['principal_email']}>"),
                 ('Signed by delegate', f"{s['delegate_name']} <{s['delegate_email']}>"), ('Delegate sign-in', s['delegate_signin']),
                 ('Grant', ' · '.join(f'{k}: {v}' for k, v in sorted(g.items()))), ('Decided at', s['decided_at']),
                 ('Disclosure hash', s['disclosure_hash']), ('Consented at', s['consented_at']),
                 ('Pages viewed', ', '.join(str(p) for p in s['pages_viewed'])), ('Client IP', s['client_ip']),
                 ('Client user agent', s['client_user_agent']), ('Native recipient', s['native_recipient_id']),
                 ('Completion audit', f"{s['completion_audit_id']} at {s['completion_audit_at']}")]
        rows += [(f'Mark {m + 1}', f"{k['text']} (page {k['page']}, box {k['box']})") for m, k in enumerate(s['marks'])]
    return rows + [('Statement', data['statement'])]


def layout(data):
    """[(page, x, y, text)] with every text inside its cell. A value that outgrows the page continues on the next
    one under the same label."""
    _font()
    items, page, y = [], 0, TOP
    for label, value in _rows(data):
        lines = wrap(visible(value), VALUE_W) if value else ['']
        for number, line in enumerate(lines):
            if y < BOTTOM:
                page, y = page + 1, TOP
                number = -1 if number else number
            if number in (0, -1):
                for i, part in enumerate(wrap(visible(label + (' (continued)' if number == -1 else '')), LABEL_W)):
                    items.append((page, LEFT, y - i * LEADING, part))
            items.append((page, VALUE_X, y, line))
            y -= LEADING
        y -= 4
    return items


def render(data):
    """PDF bytes: deterministic for the same data."""
    from pypdf import PdfReader, PdfWriter
    _font()
    buffer = io.BytesIO()
    pdf = canvas.Canvas(buffer, pagesize=letter, invariant=1, pageCompression=0)
    pdf.setTitle('Dealroom delegation certificate')
    pdf.setProducer('')
    pdf.setCreator('')
    items = layout(data)
    for number in range(max(i[0] for i in items) + 1):
        pdf.setFont(FONT, SIZE)                            # showPage() resets the graphics state: every page sets its own font
        if number == 0:
            pdf.drawString(LEFT, TOP + 24, 'Dealroom delegation certificate')
        for _, x, y, text in (i for i in items if i[0] == number):
            pdf.drawString(x, y, text)
        pdf.showPage()
    pdf.save()
    writer = PdfWriter(clone_from=PdfReader(io.BytesIO(buffer.getvalue())))
    writer.add_attachment('delegation.json', canonical(data))
    stamp = 'D:' + ''.join(c for c in data['completed_at'][:19] if c.isdigit()) + 'Z'
    writer.add_metadata({'/Title': 'Dealroom delegation certificate', '/Producer': '', '/Creator': '', '/CreationDate': stamp, '/ModDate': stamp})
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def fingerprint(data):
    return _hash(data)
