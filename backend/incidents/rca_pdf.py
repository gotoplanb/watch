"""Render an RCA as a PDF (#79): the full internal version, or the partner version, which keeps to the
plain-language sections and leaves out names, internal links, the escalation audit and the five whys."""
from io import BytesIO
from xml.sax.saxutils import escape

from reportlab.lib.pagesizes import LETTER
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.lib.units import inch
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer


def _paragraphs(text, style):
    blocks = [block.strip() for block in (text or "").split("\n\n") if block.strip()]
    return [Paragraph(escape(block).replace("\n", "<br/>"), style) for block in blocks] or \
        [Paragraph("Not written.", style)]


def _audience(case, external: bool) -> str:
    if not external:
        return "Internal RCA: full detail"
    return f"Prepared for {case.customer}" if case.customer else "Partner version"


def _window(case) -> str:
    parts = []
    if case.promoted_at:
        parts.append(f"Started {case.promoted_at:%Y-%m-%d %H:%M %Z}")
    if case.resolved_at:
        parts.append(f"Resolved {case.resolved_at:%Y-%m-%d %H:%M %Z}")
    return " · ".join(parts)


def _corrective_actions(case, body: str, external: bool) -> str:
    """The section's text plus the tracked actions; the partner version leaves out owners."""
    lines = [body] if body else []
    for task in case.remediations.select_related("owner"):
        line = f"{task.title} (due {task.due_date})"
        lines.append(line if external else f"{line}: {task.owner.username}, {task.state}")
    return "\n".join(lines)


def render(case, projection, *, external: bool) -> bytes:
    from . import rca
    styles = getSampleStyleSheet()
    body, heading = styles["BodyText"], styles["Heading2"]
    buffer = BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=LETTER, title=f"{case.number} RCA",
                            leftMargin=0.9 * inch, rightMargin=0.9 * inch)
    story = [Paragraph(escape(f"{case.number} · {case.title}"), styles["Title"]),
             Paragraph(escape(_audience(case, external)), styles["Italic"]), Spacer(1, 12),
             Paragraph(escape(_window(case)), body), Spacer(1, 12)]
    texts = {s.key: s.body for s in projection.sections.all()}
    for key in (rca.EXTERNAL_SECTIONS if external else rca.KEYS):
        text = texts.get(key, "")
        if key == "corrective_actions":
            text = _corrective_actions(case, text, external)
        story += [Paragraph(escape(rca.LABELS[key]), heading), *_paragraphs(text, body)]
    if not external:
        story += [Spacer(1, 12), Paragraph(escape(f"RCA state: {projection.state}"), styles["Italic"])]
    doc.build(story)
    return buffer.getvalue()
