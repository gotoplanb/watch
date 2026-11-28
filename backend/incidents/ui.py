"""The /ui/ class recipes (#75, the "Instrument" theme): one string per kind of element, so every
page draws a button, an input or a card the same way. They're plain Tailwind utilities, put on
elements through `{{ ui.<name> }}` (the context processor below), the `|styled` filter and the `watch_ui` tags. The Tailwind CLI scans this file, so every class here gets compiled.

Tokens (bg-panel, text-muted, border-line, status-*, tier-*, sev-*, actor-*, race-*) come from
backend/theme/tailwind.config.js. Breakpoints are `inner:` (the unfolded Duo, 640px) and `desk:`
(1024px); `@inner:` is the same width as a container query. Race mode is the `race:` variant.
"""
FOCUS = "focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent"
INPUT = ("block w-full rounded-md border border-line bg-raised px-3 py-2 text-base inner:text-sm text-ink "
         "placeholder:text-muted focus:border-accent focus:outline-none focus:ring-2 focus:ring-accent/40")
FILE = ("block w-full text-sm text-muted file:mr-3 file:rounded-md file:border-0 file:bg-raised file:px-3 "
        "file:py-1.5 file:text-sm file:font-medium file:text-ink hover:file:bg-line")
CHECK = "h-4 w-4 rounded border-line accent-accent"

RECIPES = {
    "input": INPUT,
    "file": FILE,
    "check": CHECK,
    "label": "block text-sm font-medium text-ink",
    "hint": "mt-1 text-xs text-muted",
    "field": "space-y-1.5",
    # Buttons: one primary per screen; secondary for the rest; danger/ok carry status colors.
    "btn": f"inline-flex items-center justify-center gap-1.5 rounded-md bg-accent px-3 py-2 text-sm font-semibold "
           f"text-accent-ink hover:bg-accent/90 disabled:cursor-not-allowed disabled:opacity-50 {FOCUS}",
    "btn2": f"inline-flex items-center justify-center gap-1.5 rounded-md border border-line bg-panel px-3 py-2 text-sm "
            f"font-medium text-ink hover:bg-raised disabled:cursor-not-allowed disabled:opacity-50 {FOCUS}",
    "btn_sm": f"inline-flex items-center gap-1 rounded border border-line px-2.5 py-1 text-xs font-medium text-ink "
              f"hover:bg-raised {FOCUS}",
    "btn_danger": f"inline-flex items-center justify-center gap-1.5 rounded-md border border-status-open/60 px-3 py-2 "
                  f"text-sm font-semibold text-status-open hover:bg-status-open/10 {FOCUS}",
    "btn_ok": f"inline-flex items-center justify-center gap-1.5 rounded-md border border-status-resolved/60 px-3 py-2 "
              f"text-sm font-semibold text-status-resolved hover:bg-status-resolved/10 {FOCUS}",
    "btn_t3": f"inline-flex items-center justify-center gap-1.5 rounded-md border border-tier-t3/60 px-3 py-2 "
              f"text-sm font-semibold text-tier-t3 hover:bg-tier-t3/10 {FOCUS}",
    "link": "text-accent underline-offset-2 hover:underline",
    # Surfaces and type.
    "card": "rounded-lg border border-line bg-panel p-4",
    "card_tight": "rounded-lg border border-line bg-panel p-3",
    "eyebrow": "text-xs font-semibold uppercase tracking-wider text-muted",
    "h1": "text-xl font-semibold leading-tight text-ink inner:text-2xl",
    "h2": "text-base font-semibold text-ink",
    "lede": "text-sm text-muted",
    "mono": "font-mono text-xs text-muted",
    "notice": "rounded-md border border-accent/40 bg-accent/10 px-4 py-3 text-sm text-ink",
    "error": "rounded-md border border-status-open/50 bg-status-open/10 px-4 py-3 text-sm text-ink",
    # Tables: wrap in table_wrap so wide tables scroll inside the card, never the page.
    "table_wrap": "overflow-x-auto rounded-lg border border-line bg-panel",
    "table": "w-full border-collapse text-sm",
    "th": "border-b border-line px-3 py-2 text-left text-xs font-semibold uppercase tracking-wider text-muted",
    "td": "border-b border-line px-3 py-2 align-top text-ink",
    # Tabs (aria-current marks the active one).
    "tabs": "flex gap-5 overflow-x-auto border-b border-line text-sm",
    "tab": "-mb-px whitespace-nowrap border-b-2 border-transparent py-2 text-muted hover:text-ink "
           "aria-[current=page]:border-accent aria-[current=page]:font-semibold aria-[current=page]:text-ink",
    "nav": "block rounded-md px-3 py-2 text-sm text-muted hover:bg-raised hover:text-ink "
           "aria-[current=page]:bg-raised aria-[current=page]:font-semibold aria-[current=page]:text-ink",
    "pill": "inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-xs font-semibold",
}


def recipes(_request):
    """Context processor: `{{ ui.btn }}`, `{{ ui.card }}` … on every page."""
    return {"ui": RECIPES}
