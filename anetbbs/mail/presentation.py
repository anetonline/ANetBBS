"""Shared, non-destructive display formatting for Internet Mail bodies."""
import re

from markupsafe import Markup, escape


_WORD_CHAR_RE = re.compile(r'\w')
# The OSC body excludes ESC as well as BEL so an unterminated "ESC ]"
# stops at the next ESC instead of rescanning the rest of the body
# (otherwise many unterminated OSCs cost quadratic time).
_ANSI_ESCAPE_RE = re.compile(
    r'\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[()][0-9A-Za-z])')
_CONTROL_RE = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]')


def _is_quote_intro(line):
    """True for an attribution line such as "Bob wrote:".

    Same matches as the old regex ^\\s*.+\\bwrote:\\s*$ (ignoring case),
    done with string operations because that regex backtracked badly on
    long lines of leading whitespace."""
    s = line.rstrip()
    if len(s) <= 6 or not s[-6:].lower() == 'wrote:':
        return False
    return not _WORD_CHAR_RE.match(s[-7])


def display_lines(body):
    """Return display lines with excessive blank space normalized.

    Stored message content is never changed. The single blank line between
    paragraphs is kept; longer blank runs and blank padding at the edges are
    reduced for readable WebUI and terminal views.
    """
    text = (body or '').replace('\r\n', '\n').replace('\r', '\n')
    text = _ANSI_ESCAPE_RE.sub('', text)
    text = _CONTROL_RE.sub('', text)
    raw_lines = text.split('\n')
    lines = []
    blank_pending = False
    for line in raw_lines:
        if not line.strip():
            if lines:
                blank_pending = True
            continue
        if blank_pending:
            lines.append('')
            blank_pending = False
        lines.append(line)

    # An attribution line counts as quoted when any later non-blank line
    # is a "> " quote. One reverse pass keeps this linear; scanning the
    # rest of the body for every "wrote:" line was quadratic.
    result = [None] * len(lines)
    quote_follows = False
    for index in range(len(lines) - 1, -1, -1):
        line = lines[index]
        quoted = line.lstrip().startswith('>')
        if not quoted and quote_follows and _is_quote_intro(line):
            quoted = True
        result[index] = (line, quoted)
        if line.lstrip().startswith('>'):
            quote_follows = True
    return result


def render_body_html(body):
    """Render a safe plain-text body with visually distinct quoted lines."""
    # Markup.format()/join() escape every non-Markup argument, so each
    # line is escaped by markupsafe itself; only the constant span wrapper
    # is trusted HTML.
    quoted_tpl = Markup('<span class="mail-quoted">{}</span>')
    rendered = []
    for line, quoted in display_lines(body):
        rendered.append(quoted_tpl.format(line) if quoted else escape(line))
    return Markup('\n').join(rendered)
