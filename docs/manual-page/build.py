"""Build the operating manual's reading page from docs/operating-manual.md."""
import html, re, sys
src = open(sys.argv[1]).read()
out = sys.argv[2]

def inline(t):
    t = html.escape(t, quote=False)
    t = re.sub(r"`([^`]+)`", r"<code>\1</code>", t)
    t = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", t)
    t = re.sub(r"(?<![*\w])\*([^*\n]+)\*(?!\*)", r"<em>\1</em>", t)
    return t

def slug(t):
    return re.sub(r"[^a-z0-9]+", "-", t.lower()).strip("-")[:48]

blocks = [b.strip() for b in src.split("\n\n") if b.strip()]
body, toc, intro_done = [], [], False
title = ""
for b in blocks:
    if b.startswith("# "):
        title = b[2:].strip(); continue
    if b == "---":
        continue
    if b.startswith("## "):
        h = b[3:].strip(); sid = slug(h)
        toc.append((sid, h))
        body.append(f'<section id="{sid}" aria-labelledby="{sid}-h"><h2 id="{sid}-h"><button class="from" type="button" data-from="{sid}" aria-label="Listen from {html.escape(h)}" title="Listen from here">▶</button>{inline(h)}</h2>')
        continue
    if b.startswith("### "):
        body.append(f'<h3>{inline(b[4:].strip())}</h3>'); continue
    text = " ".join(l.strip() for l in b.split("\n"))
    if text.startswith("*") and text.endswith("*") and not body:
        body.append(f'<p class="lede">{inline(text.strip("*"))}</p>'); continue
    if text.startswith("*This manual describes"):
        body.append(f'<p class="coda">{inline(text.strip("*"))}</p>'); continue
    body.append(f'<p class="say">{inline(text)}</p>')
# close sections: each <section> runs until the next one
joined, open_ = [], False
for piece in body:
    if piece.startswith("<section"):
        if open_: joined.append("</section>")
        open_ = True
    joined.append(piece)
if open_: joined.append("</section>")
toc_html = "\n".join(f'<li><a href="#{sid}">{inline(h)}</a></li>' for sid, h in toc)
words = len(re.findall(r"\w+", src))
minutes = round(words / 150)
page = open(sys.argv[3]).read().replace("{{TOC}}", toc_html).replace("{{BODY}}", "\n".join(joined)) \
    .replace("{{MINUTES}}", str(minutes)).replace("{{WORDS}}", f"{words:,}")
open(out, "w").write(page)
print(out, words, "words,", minutes, "min")
