"""Fictional D1 documents; all geometry below is specified before rule implementation.

Helvetica has a descent of 0.207 times its font size. `text` takes row bottom,
`line` takes the geometric baseline, all from the top-left.
"""
import io
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.pdfgen import canvas

SIGNER = {'name': 'Avery Example', 'email': 'avery@example.test'}
SECOND = {'name': 'Morgan Fiction', 'email': 'morgan@example.test'}
W, H = 612, 792


def pdf(pages):
    output = io.BytesIO()
    c = canvas.Canvas(output, pagesize=(W, H), invariant=1)
    for rows in pages:
        c.setFont('Helvetica', 10)
        for kind, x, y, value in rows:
            if kind == 'text':
                c.drawString(x, H - y + 2.07, value)
            elif kind == 'sized_text':
                content, font_size = value
                c.saveState()
                c.setFont('Helvetica', font_size)
                c.drawString(x, H - y + 0.207 * font_size, content)
                c.restoreState()
            elif kind == 'line':
                c.line(x, H-y, x+value, H-y)
            elif kind == 'vertical':
                c.line(x, H-y, x, H-y-value)
            elif kind == 'underscores':
                c.drawString(x, H-y+0.07, '_' * value)
            elif kind == 'sized_underscores':
                glyph_width = stringWidth('_', 'Helvetica', 10)
                # Use 10, 32 or 50 gaps so the tested widths fit PDF decimal precision.
                count = min((11, 33, 51), key=lambda n: abs(n * glyph_width - value))
                spacing = (value - count * glyph_width) / (count - 1)
                c.drawString(x, H-y+0.07, '_' * count, charSpace=spacing)
            elif kind == 'mark':
                c.circle(x, H-y, value, fill=1)
        c.showPage()
    c.save()
    return output.getvalue()


def text(value, bottom, x=72, *, font_size=10):
    if font_size != 10:
        return ('sized_text', x, bottom, (value, font_size))
    return ('text', x, bottom, value)


def line(y=600, width=180, x=120):
    return ('line', x, y, width)


def certificate(**kw):
    return [[text('Example materials certificate', 100), text('The sample materials were reviewed for this fictional exercise.', kw.pop('body', 450)), line(**kw)]]


def vendor(*, date=True, filled=False, spacing=30, x=170, y=400, dx=0, gap=10, caption=False):
    rows = [text('Example vendor form', 100), text('Please complete the blank fields below.', 240)]
    labels = ['Signature', 'Name', 'Title', 'Company'] + (['Date'] if date else [])
    for i, label in enumerate(labels):
        baseline = y + i*spacing
        left = x + (dx if i else 0)
        if (filled is True and i in {1, 2, 3}) or (filled == 'title' and i == 2) or (filled == 'date' and label == 'Date'):
            value = {'Name': 'Avery Example', 'Title': 'Coordinator', 'Company': 'Example Lantern LLC', 'Date': '2026-11-28'}[label]
            rows.append(text(label + ': ' + value, baseline, 72))
            continue
        if caption:
            rows.append(text(label + ':', baseline+gap+10, left+dx))
        else:
            rows.append(text(label + ':', baseline, left-gap-stringWidth(label+':', 'Helvetica', 10)))
        rows.append(line(baseline, 180, left))
    return [rows]


def letter(*, gap=48, dx=0, closing='Sincerely,', email=False, pages=1, date=False):
    rows = [text('Example project update', 100), text('The fictional project is ready for your review.', 300)]
    if email:
        rows[:1] = [text('From: avery@example.test', 90), text('To: morgan@example.test', 110), text('Date: 28 November 2026', 130), text('Subject: Example project update', 150)]
    rows += [text(closing, 450), text('Avery Example', 450+gap+10, 72+dx)]
    if date:
        left = 72 + dx
        rows += [text('Date:', 580, left - 10 - stringWidth('Date:', 'Helvetica', 10)), line(580, 120, left)]
    return ([[text('Example correspondence', 100), text('The review continues on the next page.', 300)]] if pages == 2 else []) + [rows]


def positives():
    yield 'certificate', certificate(), [('SIGNATURE', 1, 120, 582, 180, 18)], SIGNER
    for width in (80, 80.1, 299.9, 300):
        yield 'certificate-width-' + str(width), certificate(width=width), [('SIGNATURE', 1, 120, 582, min(width, 220), 18)], SIGNER
    attestation = [[text('Example attestation', 100), text('The following fictional statement is confirmed.', 450), ('underscores', 120, 600, 32)]]
    yield 'attestation', attestation, [('SIGNATURE', 1, 120, 582, 32*5.56, 18)], SIGNER
    for date in (False, True):
        boxes = [('SIGNATURE', 1, 170, 382, 180, 18), ('NAME', 1, 170, 416, 180, 13), ('TEXT', 1, 170, 446, 180, 13), ('TEXT', 1, 170, 476, 180, 13)]
        if date:
            boxes.append(('DATE', 1, 170, 506, 180, 13))
        yield 'vendor-' + str(date), vendor(date=date), boxes, SIGNER
    yield 'vendor-filled-date', vendor(filled='date', spacing=40), [('SIGNATURE', 1, 170, 382, 180, 18), ('NAME', 1, 170, 426, 180, 13), ('TEXT', 1, 170, 466, 180, 13), ('TEXT', 1, 170, 506, 180, 13)], SIGNER
    for email, pages, date in ((False, 1, False), (False, 1, True), (True, 1, False), (True, 2, False)):
        boxes = [('SIGNATURE', pages, 72, 474, 220, 18)]
        if date:
            boxes.append(('DATE', pages, 72, 566, 120, 13))
        yield f'closing-{email}-{pages}-{date}', letter(email=email, pages=pages, date=date), boxes, SIGNER


def negatives():
    yield 'two-lines', certificate()[0] + [line(660)], SIGNER
    for caption in ('Received by', 'Accepted by', 'Authorized signature', 'Witness', 'Notary', 'Countersignature', 'Approved by'):
        yield caption, certificate()[0] + [text(caption + ':', 600, 40)], SIGNER
    for caption in ('cc: Morgan Fiction', 'bcc: Morgan Fiction', 'copy to: Morgan Fiction'):
        yield caption, letter()[0] + [text(caption, 650)], SIGNER
    yield 'wrong-name-above', certificate()[0] + [text('Morgan Fiction', 550)], SIGNER
    yield 'other-company', certificate()[0] + [text('ACME HOLDINGS LLC', 550)], SIGNER
    yield 'unresolved-party', certificate()[0] + [text('RECIPIENT:', 550)], SIGNER
    yield 'wrong-closing-name', [r if r[3] != 'Avery Example' else text('Morgan Fiction', r[2]) for r in letter()[0]], SIGNER
    yield 'second-closing', letter()[0] + [text('Regards,', 650)], SIGNER
    yield 'quoted-thread', letter()[0] + [text('On Tuesday, Morgan Fiction wrote:', 650)], SIGNER
    yield 'table', certificate()[0] + [('vertical', 120, 580, 40)], SIGNER
    yield 'mark-in-box', certificate()[0] + [('mark', 150, 590, 3)], SIGNER
    yield 'scan', [line()], SIGNER
    yield 'filled-signature', certificate()[0] + [text('Avery Example', 595, 130)], SIGNER
    yield 'contact', certificate()[0] + [text('Email:', 600, 72)], SIGNER
    yield 'body-after', certificate()[0] + [text('Additional instructions follow here.', 680)], SIGNER
