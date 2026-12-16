"""Replay a captured demo session of this skill as a Claude-Code-like terminal transcript.

This script runs nothing: it prints docs/demo/session.json, whose tool outputs were captured by
running the skill's scripts on the synthetic test image (evals/make_fixtures.py --only basic).
Claude's messages, the typing and the pacing are scripted; long lines are wrapped or trimmed to
the terminal width. Stdlib only. docs/demo/demo.tape records it with vhs; docs/demo/build.sh
turns the recording into docs/assets/demo.gif.

Usage:
    python3 docs/demo/replay.py [--session PATH] [--speed 2] [--no-color] [--width 104]
"""
from __future__ import annotations

import argparse
import json
import sys
import textwrap
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

RESET = "\x1b[0m"
BOLD = "\x1b[1m"


def rgb(red: int, green: int, blue: int, background: bool = False) -> str:
    """Return a 24-bit ANSI color escape."""
    return f"\x1b[{48 if background else 38};2;{red};{green};{blue}m"


FG_TEXT = rgb(228, 228, 231)
FG_DIM = rgb(161, 161, 170)
FG_FAINT = rgb(113, 113, 122)
FG_CLAUDE = rgb(217, 119, 87)
FG_TOOL = rgb(74, 222, 128)
FG_USER = rgb(250, 250, 250)
HIGHLIGHT = rgb(253, 224, 71, background=True) + rgb(24, 24, 27)
# The inset marker is one white cell at the top right, one column in from the edge (the edge column
# would leave a pending wrap). compose.py finds the frames that show it and overlays the rendered
# page over the blank rows the inset_on step reserves. Transcript lines stay shorter than the
# width, so they never reach the marker cell.
MARKER = rgb(255, 255, 255, background=True)


class Terminal:
    """Paced, optionally colored writer for the transcript."""

    def __init__(self, width: int, speed: float, color: bool) -> None:
        self.width = width
        self.text_width = width - 1
        self.speed = speed
        self.color = color
        self.inset = False

    def style(self, codes: str, text: str) -> str:
        """Wrap text in ANSI codes when color is on."""
        return f"{codes}{text}{RESET}" if self.color and text else text

    def sleep(self, seconds: float) -> None:
        """Pause, scaled by the speed factor."""
        if seconds > 0:
            time.sleep(seconds / self.speed)

    def write(self, text: str) -> None:
        """Write and flush."""
        sys.stdout.write(text)
        sys.stdout.flush()

    def newline(self) -> None:
        """End a line; keep the inset marker on screen after the scroll."""
        self.write("\n")
        if self.inset:
            self.draw_marker(True)

    def draw_marker(self, on: bool) -> None:
        """Draw or clear the inset marker cell without moving the cursor."""
        if not self.color:
            return
        cell = self.style(MARKER, " ") if on else " "
        self.write(f"\x1b7\x1b[1;999H\x1b[D{cell}\x1b8")

    def line(self, text: str = "") -> None:
        """Print one finished line."""
        self.write(text)
        self.newline()

    def stream(self, prefix: str, body: str, codes: str, cps: float, indent: int) -> None:
        """Type wrapped text character by character after a styled prefix."""
        lines = wrap(body, self.text_width - indent) or [""]
        for number, part in enumerate(lines):
            self.write(prefix if number == 0 else " " * indent)
            for char in part:
                self.write(self.style(codes, char))
                self.sleep(1.0 / cps)
            self.newline()


def wrap(text: str, width: int) -> List[str]:
    """Word-wrap text to width without breaking on hyphens."""
    return textwrap.wrap(text, width=width, break_on_hyphens=False, break_long_words=True)


def trim(text: str, width: int) -> str:
    """Cut text to width, ending in '...' when it was longer."""
    return text if len(text) <= width else text[: width - 3] + "..."


def highlight(term: Terminal, text: str, marks: Sequence[str], base: str) -> str:
    """Style a line in the base color with the given substrings highlighted."""
    if not term.color:
        return text
    pieces: List[str] = []
    rest = text
    while rest:
        found = [(rest.find(mark), mark) for mark in marks if mark and rest.find(mark) >= 0]
        if not found:
            pieces.append(term.style(base, rest))
            break
        start, mark = min(found)
        pieces.append(term.style(base, rest[:start]))
        pieces.append(term.style(HIGHLIGHT, mark))
        rest = rest[start + len(mark):]
    return "".join(pieces)


def show_header(term: Terminal, session: Dict[str, Any]) -> None:
    """Print a plain welcome box and an honest note about the replay."""
    inner = 56
    rows = [
        term.style(BOLD + FG_TEXT, "Claude Code"),
        "",
        term.style(FG_DIM, f"cwd:   {session['cwd']}"),
        term.style(FG_DIM, f"skill: {session['skill']}"),
        term.style(FG_DIM, "$S:    the skill's scripts folder"),
    ]
    plain = ["Claude Code", "", f"cwd:   {session['cwd']}", f"skill: {session['skill']}",
             "$S:    the skill's scripts folder"]
    term.line(term.style(FG_FAINT, "+" + "-" * (inner + 2) + "+"))
    for styled, raw in zip(rows, plain):
        pad = " " * (inner - len(raw))
        term.line(term.style(FG_FAINT, "| ") + styled + pad + term.style(FG_FAINT, " |"))
    term.line(term.style(FG_FAINT, "+" + "-" * (inner + 2) + "+"))
    term.line(term.style(FG_FAINT, "  replay on a synthetic test disk image; names and data are fictitious"))
    term.line()


def show_user(term: Terminal, step: Dict[str, Any]) -> None:
    """Blink an empty prompt, then type the user's request (or paste it line by line)."""
    cursor = term.style(FG_USER, "_")
    for _ in range(step.get("blinks", 2)):
        term.write("\r" + term.style(FG_DIM, "> ") + cursor)
        term.sleep(0.25)
        term.write("\r" + term.style(FG_DIM, "> ") + " ")
        term.sleep(0.25)
    term.write("\r")
    prefix = term.style(FG_DIM, "> ")
    chunk = step.get("chunk_delay")
    if chunk is None:
        term.stream(prefix, step["text"], FG_USER, step.get("cps", 55.0), 2)
    else:
        for number, part in enumerate(wrap(step["text"], term.text_width - 2)):
            term.line((prefix if number == 0 else "  ") + term.style(FG_USER, part))
            term.sleep(chunk)
    term.line()
    term.sleep(step.get("hold", 1.0))


def show_say(term: Terminal, step: Dict[str, Any]) -> None:
    """Stream one of Claude's messages."""
    term.stream(term.style(FG_CLAUDE, "* "), step["text"], FG_TEXT, step.get("cps", 180.0), 2)
    term.line()
    term.sleep(step.get("pause", 0.5))


def show_tool(term: Terminal, step: Dict[str, Any]) -> None:
    """Print a tool call, its (selected) captured output, and a collapsed-lines note."""
    call = f"{step['name']}({step['arg']})"
    parts = wrap(call, term.text_width - 2)
    head = parts[0]
    name = step["name"]
    term.line(term.style(FG_TOOL, "* ") + term.style(BOLD + FG_TEXT, name)
              + term.style(FG_TEXT, head[len(name):]))
    for part in parts[1:]:
        term.line("    " + term.style(FG_TEXT, part))
    term.sleep(step.get("run", 0.5))
    output: List[str] = step.get("output", [])
    show: Optional[List[int]] = step.get("show")
    picked = [output[index] for index in show] if show is not None else output
    marks: List[str] = step.get("highlight", [])
    for number, text in enumerate(picked):
        prefix = "  L " if number == 0 else "    "
        shown = highlight(term, trim(text, term.text_width - 4), marks, FG_DIM)
        term.line(term.style(FG_FAINT, prefix) + shown)
        term.sleep(step.get("line_delay", 0.0))
    hidden = len(output) - len(picked)
    if hidden:
        noun = "line" if hidden == 1 else "lines"
        term.line(term.style(FG_FAINT, f"    ... +{hidden} {noun} (ctrl+o to expand)"))
    term.line()
    term.sleep(step.get("pause", 0.5))


def show_quote(term: Terminal, step: Dict[str, Any]) -> None:
    """Print a line Claude quotes from a work file."""
    term.line("  " + term.style(FG_TEXT, trim(step["text"], term.text_width - 2)))
    term.line()
    term.sleep(step.get("pause", 1.0))


def show_report(term: Terminal, step: Dict[str, Any]) -> None:
    """Print the final report as one block."""
    for number, text in enumerate(step["lines"]):
        prefix = term.style(FG_CLAUDE, "* ") if number == 0 else "  "
        for index, part in enumerate(wrap(text, term.text_width - 4)):
            lead = prefix if index == 0 else "    "
            term.line(lead + term.style(FG_TEXT if number == 0 else FG_DIM, part))
    term.line()


def replay(session: Dict[str, Any], term: Terminal, final_hold: float) -> None:
    """Play every step of the session."""
    term.write("\x1b[?25l\x1b[2J\x1b[H")
    try:
        for step in session["steps"]:
            kind = step["type"]
            if kind == "header":
                show_header(term, session)
            elif kind == "user":
                show_user(term, step)
            elif kind == "say":
                show_say(term, step)
            elif kind == "tool":
                show_tool(term, step)
            elif kind == "quote":
                show_quote(term, step)
            elif kind == "report":
                show_report(term, step)
            elif kind in ("inset_on", "inset_off"):
                # Blank rows give the page overlay an empty area that later output cannot reach.
                for _ in range(step.get("reserve", 0)):
                    term.line()
                term.inset = kind == "inset_on"
                term.draw_marker(term.inset)
                term.sleep(step.get("pause", 0.0))
            elif kind == "sleep":
                term.sleep(step["seconds"])
            else:
                raise ValueError(f"unknown step type: {kind}")
        term.sleep(final_hold)
    finally:
        term.write(RESET + "\x1b[?25h")


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Parse arguments and replay the session."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--session", type=Path, default=Path(__file__).with_name("session.json"))
    parser.add_argument("--speed", type=float, default=1.0, help="pacing factor; 2 plays twice as fast")
    parser.add_argument("--width", type=int, default=104, help="terminal columns")
    parser.add_argument("--no-color", action="store_true")
    parser.add_argument("--final-hold", type=float, default=6.0, help="seconds to keep the report on screen")
    args = parser.parse_args(argv)
    session = json.loads(args.session.read_text(encoding="utf-8"))
    term = Terminal(args.width, max(args.speed, 0.01), not args.no_color)
    replay(session, term, args.final_hold)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
