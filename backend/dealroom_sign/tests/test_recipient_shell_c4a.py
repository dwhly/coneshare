"""C4a: the counterparty pages use the shared Fleet visitor shell, the same as Sign's signing page.

Live walk (dealroom-sign/c2a): Send's recipient pages (entry, context, done) rendered a plain "Fleet | Dealroom" text
header and hand-styled buttons, while Sign's signing page uses the visitor header, lockup and Theme button, the
context bar and fds buttons. On "Signed", the two download buttons sat jammed together.
"""
import re
from types import SimpleNamespace

from django.template.loader import render_to_string


def _render(state, **extra):
    access = SimpleNamespace(
        name='Lee Harbor', email='lee@harborlight.fleet.test', workflow_id='wf',
        sender={'name': 'Dan', 'company': ''}, workflow=SimpleNamespace(state=extra.pop('wstate', 'done')),
        context={'title': 'Harbor Light Mutual NDA', 'pages': 2, 'signatures': 1, 'due_at': '22 Nov 2026', 'note': ''})
    ctx = {'state': state, 'access': access, 'csrf': 'x', 'asset_prefix': '/s/assets', 'disclosure_hash': 'h',
           'entry_path': '/s/cap/enter', 'title': 'Harbor Light Mutual NDA', 'sender_name': 'Dan'}
    ctx.update(extra)
    return render_to_string('dealroom_sign/recipient.html', ctx)


def test_recipient_pages_use_the_shared_visitor_header():
    for state in ['entry', 'welcome', 'signed', 'help']:
        html = _render(state)
        assert 'fds-header dr-header dr-header--visitor' in html, state
        assert 'class="fds-lockup"' in html and 'data-fds-theme-toggle' in html, state
        assert '<header>Fleet | Dealroom</header>' not in html, state


def test_recipient_actions_are_fds_buttons_with_no_bespoke_button_css():
    for state in ['entry', 'welcome', 'signed']:
        html = _render(state)
        buttons = re.findall(r'<button\b[^>]*>', html)
        content = [b for b in buttons if 'data-fds-theme-toggle' not in b]
        assert content, state
        assert all('fds-btn' in b for b in content), (state, content)
        assert not re.search(r'(^|[}\s])button\s*\{', html.split('</style>')[0].split('<style>')[-1]), state


def test_signed_downloads_sit_in_a_spaced_action_row():
    html = _render('signed')
    row = re.search(r'<div class="dr-recipient-actions">(.*?)</div>', html, re.S)
    assert row, html
    assert 'Download signed PDF' in row[1] and 'Download certificate' in row[1]
    assert 'fds-btn fds-btn--primary' in row[1]
    assert '.dr-recipient-actions{display:flex;flex-wrap:wrap;gap:var(--space-3)' in html.replace(' ', '')


def test_signed_headline_matches_whether_the_copy_is_ready():
    assert 'your copy is ready' in _render('signed', wstate='done')
    pending = _render('signed', wstate='sent')
    assert 'your copy is not ready yet' in pending and 'your copy is ready' not in pending
    assert 'will follow' not in pending and 'emailed' not in pending.replace('delivery by email is not guaranteed', '')   # no promise of an emailed copy
    assert 'download your signed copy' in pending                                     # the reliable path is the personal link


def test_checking_state_does_not_promise_an_emailed_copy():
    html = _render('checking')
    assert 'will follow' not in html and 'download' in html


def test_context_bar_names_the_document_and_signer_only_after_the_session_starts():
    welcome = _render('welcome')
    bar = re.search(r'<div class="dr-context"[^>]*>(.*?)</div>', welcome, re.S)[1]
    assert 'Harbor Light Mutual NDA' in bar and 'Lee Harbor' in bar and 'lee@harborlight.fleet.test' in bar
    entry = _render('entry')
    assert 'Harbor Light Mutual NDA' not in entry and 'lee@harborlight' not in entry and 'Lee Harbor' not in entry


def test_visitor_theme_button_stays_on_one_line_like_signs_header():
    import os
    css = open(os.path.join(os.path.dirname(__file__), '..', '..', '..', 'frontend', 'public', 'dealroom', 'shell.css'), encoding='utf-8').read()
    assert '.dr-header--visitor .fds-header__utils .fds-btn { white-space: nowrap; }' in css


def _product(html):
    return re.search(r'<span class="fds-lockup__product">([^<]+)</span>', html)[1]


def test_app_is_called_sign_while_signing_and_dealroom_once_signed():
    for state in ['entry', 'welcome', 'alternate', 'disclosure', 'checking', 'waiting']:
        assert _product(_render(state)) == 'Sign', state
        assert 'aria-label="Fleet Sign"' in _render(state), state
    assert _product(_render('signed')) == 'Dealroom'
    assert 'aria-label="Fleet Dealroom"' in _render('signed')


def test_theme_control_is_a_small_sun_or_moon_icon():
    # Owner, 15 Nov 2026: "really just an icon like a moon or a sun". theme.js still cycles auto -> light -> dark and
    # keeps the full label as the accessible name; the icon follows <html data-theme-choice>. Icons are same-origin
    # files because Send's CSP (default-src 'self') blocks data: images.
    import re
    from pathlib import Path
    public = Path(__file__).resolve().parents[3] / 'frontend' / 'public' / 'dealroom'
    css = (public / 'shell.css').read_text()
    rule = re.search(r'\.fds-header \[data-fds-theme-toggle\] \{([^}]*)\}', css)
    assert rule, 'icon-button rule for the theme toggle'
    for prop in ('font-size: 0', 'width: 32px', 'height: 32px', 'padding: 0', 'border-color: transparent'):
        assert prop in rule.group(1), prop
    assert re.search(r'\.fds-header \[data-fds-theme-toggle\]::after \{[^}]*inset: -6px', css), '44px tap area'
    for choice, icon in (('light', 'sun'), ('dark', 'moon'), ('system', 'sun-moon')):
        assert f'[data-theme-choice="{choice}"] .fds-header [data-fds-theme-toggle]' in css and f'icons/{icon}.svg' in css
        svg = (public / 'icons' / f'{icon}.svg').read_text()
        assert svg.startswith('<svg') and 'currentColor' not in svg  # used as a mask: shape only


def test_visitor_header_lines_up_with_signs_on_phones_and_auto_icon_is_lucides_sun_moon():
    # Measured 15 Nov 2026: on a 390px phone Send's lockup sat at 40px (header 16 + container 24) vs Sign's 24px, because
    # the phone rule `.dr-header.fds-header { padding: 0 16px }` came after the visitor reset. Auto read as a plain sun.
    import re
    from pathlib import Path
    public = Path(__file__).resolve().parents[3] / 'frontend' / 'public' / 'dealroom'
    css = (public / 'shell.css').read_text()
    phone = css[css.index('@media (max-width: 720px) {'):]
    phone = phone[:phone.index('\n}')]
    assert phone.index('.dr-header--visitor.fds-header { padding: 0; }') > phone.index('.dr-header.fds-header {')
    assert 'M14.837 16.385a6 6 0 1 1-7.223-7.222' in (public / 'icons' / 'sun-moon.svg').read_text()
    assert re.search(r'@media \(hover: hover\) \{\s*\.fds-header \[data-fds-theme-toggle\]:hover', css)
    assert not re.search(r'^\.fds-header \[data-fds-theme-toggle\]:hover', css, re.M)  # no sticky chip after a tap
