"""Split script.md's "## Narration" into spoken sections: "**<n> · ...**" headings, "> " lines are spoken.
Writes <out>/sections.json ({"1": "...", ...}). Used by narrate.sh and build.sh."""
import json
import pathlib
import re
import sys

text = pathlib.Path(sys.argv[1]).read_text().split("## Narration", 1)[1]
sections, cur = {}, None
for line in text.splitlines():
    m = re.match(r"\*\*(\d+) · ", line)
    if m:
        cur = int(m.group(1))
    elif line.startswith("> ") and cur:
        sections[cur] = (sections.get(cur, "") + " " + line[2:].strip()).strip()
pathlib.Path(sys.argv[2], "sections.json").write_text(json.dumps(sections, indent=1))
print(f"{len(sections)} sections, {sum(map(len, sections.values()))} characters")
