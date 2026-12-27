"""Draws the README's pictures, light and dark. Run it after changing a number in the README.

    uv run --no-project --with fonttools --with brotli python docs/assets/make.py Archivo.ttf

Archivo.ttf is the variable font from https://github.com/google/fonts/tree/main/ofl/archivo. Each picture carries
only the letters it uses, because GitHub blocks fonts from elsewhere. Archivo-OFL.txt is the font's licence.
"""

from __future__ import annotations

import base64
import io
import sys
from html import escape
from pathlib import Path

from fontTools import subset
from fontTools.ttLib import TTFont
from fontTools.varLib.instancer import instantiateVariableFont

HERE = Path(__file__).parent
FACES = {"display": (800, 125), "body": (400, 100), "strong": (650, 100), "small": (500, 88)}
THEMES = {
    "dark": {
        "panel": "#141A22",
        "inset": "#0E1319",
        "line": "#2A333F",
        "ink": "#E8EDF3",
        "soft": "#97A3B1",
        "key": "#FF8A47",
        "key_bg": "#3A2112",
        "alt": "#86A2FF",
        "alt_bg": "#1A2445",
    },
    "light": {
        "panel": "#FFFFFF",
        "inset": "#F5F7F9",
        "line": "#D5DBE2",
        "ink": "#121821",
        "soft": "#566170",
        "key": "#C2410C",
        "key_bg": "#FDECE0",
        "alt": "#2F54D6",
        "alt_bg": "#E9EEFC",
    },
}


class Fonts:
    def __init__(self, path: str) -> None:
        self.files = {}
        for name, (weight, width) in FACES.items():
            font = instantiateVariableFont(TTFont(path), {"wght": weight, "wdth": width})
            data = io.BytesIO()
            font.save(data)
            self.files[name] = data.getvalue()
        self.open = {name: TTFont(io.BytesIO(data)) for name, data in self.files.items()}

    def width(self, face: str, size: float, text: str) -> float:
        font = self.open[face]
        letters, advances = font.getBestCmap(), font["hmtx"]
        return sum(advances[letters[ord(c)]][0] for c in text) * size / font["head"].unitsPerEm

    def css(self, face: str, text: str) -> str:
        options = subset.Options(flavor="woff2", layout_features=["kern", "liga"])
        font = TTFont(io.BytesIO(self.files[face]))
        cutter = subset.Subsetter(options)
        cutter.populate(text=text)
        cutter.subset(font)
        data = io.BytesIO()
        font.flavor = "woff2"
        font.save(data)
        code = base64.b64encode(data.getvalue()).decode()
        return (
            f'@font-face{{font-family:"{face}";src:url(data:font/woff2;base64,{code}) format("woff2")}}'
            f".{face}{{font-family:{face},'Segoe UI',-apple-system,Helvetica,Arial,sans-serif}}"
        )


class Picture:
    def __init__(self, fonts: Fonts, theme: str, width: int, height: int, label: str) -> None:
        self.fonts, self.colour, self.size, self.label = fonts, THEMES[theme], (width, height), label
        self.parts: list[str] = []
        self.used: dict[str, set[str]] = {}
        self.box(0.5, 0.5, width - 1, height - 1, "panel", "line", 16)

    def box(self, x, y, w, h, fill, stroke=None, radius=10, extra="") -> None:
        edge = f' stroke="{self.colour[stroke]}"' if stroke else ""
        self.parts.append(
            f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="{radius}" '
            f'fill="{self.colour[fill]}"{edge}{extra}/>'
        )

    def text(self, x, y, text, face="body", size=17, fill="ink", anchor="start") -> float:
        self.used.setdefault(face, set()).update(text)
        self.parts.append(
            f'<text x="{x}" y="{y}" class="{face}" font-size="{size}" text-anchor="{anchor}" '
            f'fill="{self.colour[fill]}">{escape(text)}</text>'
        )
        return self.fonts.width(face, size, text)

    def lines(self, x, y, room, text, face="body", size=17, fill="ink", step=1.4) -> float:
        """Wrapped text. Returns the baseline of the line that would follow."""
        line = ""
        for word in text.split():
            if line and self.fonts.width(face, size, f"{line} {word}") > room:
                self.text(x, y, line, face, size, fill)
                y, line = y + size * step, word
            else:
                line = f"{line} {word}".strip()
        self.text(x, y, line, face, size, fill)
        return y + size * step

    def arrow(self, path: str, tip: tuple[float, float], colour="soft") -> None:
        x, y = tip
        self.parts.append(
            f'<path d="{path}M{x - 6} {y - 5}L{x} {y}L{x - 6} {y + 5}" fill="none" '
            f'stroke="{self.colour[colour]}" stroke-width="1.6" stroke-linecap="round"/>'
        )

    def save(self, name: str) -> None:
        fonts = "".join(self.fonts.css(face, "".join(sorted(used))) for face, used in self.used.items())
        w, h = self.size
        label = escape(self.label, quote=True)
        (HERE / name).write_text(
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}" viewBox="0 0 {w} {h}" role="img" '
            f'aria-label="{label}"><title>{label}</title><style>{fonts}</style>{"".join(self.parts)}</svg>\n',
            encoding="utf-8",
            newline="\n",
        )


def message(p: Picture, x, y, w, h, channel, text, private=False) -> None:
    p.box(x, y, w, h, "key_bg" if private else "inset", "key" if private else "line")
    p.text(x + 18, y + 28, channel, "strong", 15.5, "key" if private else "soft")
    p.lines(x + 18, y + 54, w - 36, text, size=17)


def hero(fonts: Fonts, theme: str) -> None:
    p = Picture(
        fonts,
        theme,
        880,
        640,
        "indexer. Your agents know what you know, and nothing you can't open. "
        "Asha and Ben ask why the billing cutover moved. Asha is in the private leads channel and gets two "
        "messages. Ben isn't, and gets one, with no sign that another exists.",
    )
    p.text(38, 88, "indexer", "display", 60)
    p.lines(
        40,
        130,
        640,
        "Company context for AI agents. Each agent finds what its person can open, and nothing else.",
        size=21,
        fill="soft",
    )
    p.box(40, 192, 800, 62, "inset", "line", 31)
    p.text(66, 230, "Why did the billing cutover move?", "strong", 21)
    p.text(814, 230, "two people ask", size=17, fill="soft", anchor="end")
    for x, name, about in ((40, "Asha", "in the private leads channel"), (450, "Ben", "not in it")):
        width = p.text(x + 2, 304, name, "display", 25)
        p.text(x + 14 + width, 304, about, size=17, fill="soft")
    open_text = "The billing cutover moved from 30 September to 15 November."
    message(p, 40, 326, 390, 98, "# billing", open_text)
    message(p, 450, 326, 390, 98, "# billing", open_text)
    message(
        p,
        40,
        438,
        390,
        98,
        "# leads, private",
        "Billing cutover: we move it because the Acme contract is not signed.",
        private=True,
    )
    p.parts.append(f'<line x1="40" y1="566" x2="840" y2="566" stroke="{p.colour["line"]}"/>')
    p.text(40, 602, "Ben's agent isn't told that anything was left out.", "strong", 18.5)
    p.text(840, 602, "From the demo below", size=16, fill="soft", anchor="end")
    p.save(f"hero-{theme}.svg")


def flow(fonts: Fonts, theme: str) -> None:
    p = Picture(
        fonts,
        theme,
        880,
        420,
        "How it works. Slack, GitHub and Linear are copied into one SQLite file "
        "with their reader lists. Every call checks what this person can open, then ranks only that text. "
        "The agent gets passages with links over MCP.",
    )
    p.text(38, 58, "One file. One check. Every call.", "display", 27)
    for y, name in ((120, "Slack"), (180, "GitHub"), (240, "Linear")):
        p.box(40, y, 124, 46, "inset", "line")
        p.text(60, y + 29, name, "strong", 17)
        p.parts.append(
            f'<path d="M164 {y + 23}H188V203" fill="none" stroke="{p.colour["soft"]}" stroke-width="1.6"/>'
        )
    p.arrow("M188 203H212", (212, 203))
    p.box(216, 110, 196, 186, "alt_bg", "alt", 12)
    p.text(236, 144, "One SQLite file", "strong", 18.5)
    for y, line in ((174, "The text"), (200, "Who can read it"), (226, "The search index")):
        p.text(236, y, line, fill="soft")
    p.text(236, 272, "On your machine", "small", 16, "alt")
    p.arrow("M412 203H438", (438, 203))
    p.box(442, 110, 220, 186, "key_bg", "key", 12)
    p.text(462, 144, "Can this person", "strong", 18.5)
    p.text(462, 168, "open it?", "strong", 18.5)
    p.lines(
        462,
        200,
        186,
        "Hidden text is dropped before ranking, so it can't shift the results.",
        size=16,
        fill="soft",
    )
    p.text(462, 280, "Not sure means no", "small", 16, "key")
    p.arrow("M662 203H688", (688, 203))
    p.box(692, 110, 148, 186, "inset", "line", 12)
    p.text(712, 144, "Your agent", "strong", 18.5)
    p.lines(712, 174, 116, "Passages with author, date and link, over MCP", size=16, fill="soft")
    p.parts.append(f'<line x1="40" y1="332" x2="840" y2="332" stroke="{p.colour["line"]}"/>')
    for x, title, text in (
        (40, "Read-only", "Nothing can write to your tools"),
        (316, "No model needed", "Searching calls no AI model"),
        (592, "No telemetry", "The index stays with you"),
    ):
        p.text(x, 366, title, "strong", 17.5)
        p.text(x, 390, text, size=16, fill="soft")
    p.save(f"flow-{theme}.svg")


def proof(fonts: Fonts, theme: str) -> None:
    p = Picture(
        fonts,
        theme,
        880,
        372,
        "We tried to make it leak. 531 scenarios with people removed, messages deleted "
        "or requests failing: no leak found. 10,425 access questions about an invented company of "
        "80 people, asked twice: no leak found. 1,794 automatic tests. All against fake servers.",
    )
    p.text(38, 58, "We tried to make it leak", "display", 27)
    p.lines(
        40,
        90,
        800,
        "The leak tests ask one thing: did anyone get something they can't open at the source?",
        fill="soft",
    )
    big = (
        (
            40,
            "531",
            "source scenarios",
            "People removed, messages deleted, and requests to Slack, GitHub or Linear that keep failing.",
        ),
        (
            316,
            "10,425",
            "access questions, asked twice",
            "An invented company of 80 people and 15,000 records, in process and over HTTP.",
        ),
        (
            592,
            "1,794",
            "automatic tests in all",
            "They need no network and no accounts, so you can run them too.",
        ),
    )
    for x, number, title, text in big:
        p.text(x - 2, 164, number, "display", 46, "key")
        p.text(x, 194, title, "strong", 17)
        p.lines(x, 220, 236, text, size=16, fill="soft")
    p.box(40, 292, 800, 50, "key_bg", None, 10)
    width = p.text(60, 324, "No leak found.", "strong", 18.5, "key")
    p.text(72 + width, 324, "The sources were fake servers. A live workspace is the next test.", size=17)
    p.save(f"proof-{theme}.svg")


def answers(fonts: Fonts, theme: str) -> None:
    p = Picture(fonts, theme, 880, 330, "Showing agents 20 results instead of 10 raised the answer score from 62.1 to "
                "71.6 out of 100, on 150 questions. The 95% range for the gain is 2.9 to 16.1 points.")
    p.text(38, 58, "Better answers, same cost", "display", 27)
    p.lines(40, 90, 800, "Answer score out of 100. The same 150 questions, agent and judge for every row.",
            fill="soft")
    rows = (("First version", 62.1, False), ("After our reviews", 62.1, False), ("With 20 results", 71.6, True))
    for y, (name, score, best) in zip((122, 164, 206), rows, strict=True):
        p.text(40, y + 20, name, "strong" if best else "body", 17.5)
        p.box(216, y, 540, 28, "inset", None, 5)
        p.box(216, y, round(5.4 * score, 1), 28, "key" if best else "line", None, 5)
        p.text(840, y + 21, str(score), "display", 21, "key" if best else "ink", anchor="end")
    p.text(40, 276, "+9.4 points, and likely between 3 and 16", "strong", 18.5)
    p.text(40, 302, "We tuned on these questions, so 430 unopened ones must still confirm it.", size=16.5,
           fill="soft")
    p.save(f"answers-{theme}.svg")


def social(fonts: Fonts) -> None:
    """1280 x 640, GitHub's size for a social preview. Upload it as PNG in the repository settings."""
    p = Picture(
        fonts,
        "dark",
        1280,
        640,
        "indexer. Company context for AI agents, limited to what each person can open.",
    )
    p.text(76, 190, "indexer", "display", 112)
    p.lines(
        80,
        262,
        1000,
        "Company context for AI agents. Each agent finds what its person can open, and nothing else.",
        size=38,
        fill="soft",
    )
    x = 80
    for name in ("Slack", "GitHub", "Linear"):
        w = round(fonts.width("strong", 30, name)) + 64
        p.box(x, 420, w, 76, "inset", "line", 12)
        p.text(x + 32, 468, name, "strong", 30)
        x += w + 20
    p.arrow(f"M{x} 458H{x + 56}", (x + 56, 458))
    x += 80
    w = round(fonts.width("strong", 30, "Can this person open it?")) + 64
    p.box(x, 420, w, 76, "key_bg", "key", 12)
    p.text(x + 32, 468, "Can this person open it?", "strong", 30, "key")
    p.text(80, 570, "Open source, self-hosted, over MCP", size=28, fill="soft")
    p.save("social.svg")


def main() -> None:
    fonts = Fonts(sys.argv[1])
    for theme in THEMES:
        hero(fonts, theme)
        flow(fonts, theme)
        proof(fonts, theme)
        answers(fonts, theme)
    social(fonts)


if __name__ == "__main__":
    main()
