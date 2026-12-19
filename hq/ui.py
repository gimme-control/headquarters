import asyncio
import json
import os
import shlex
import sqlite3
import subprocess
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import ClassVar

from rich.console import Group
from rich.markdown import Heading, Markdown
from rich.padding import Padding
from rich.table import Table
from rich.text import Text
from textual import on
from textual.app import App
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.events import Click
from textual.screen import ModalScreen
from textual.widgets import (
    Button,
    DataTable,
    Input,
    Label,
    OptionList,
    RichLog,
    Select,
    Static,
    TabbedContent,
    TabPane,
    TextArea,
)

from . import backends, bridge, chat, inbox, learning, memory, session, store, usage
from .cli import ensure_worker
from .routing import available_models
from . import reader, study
from .worker import evidence, log_path

PRIORITY = {1: "Critical", 2: "High", 3: "Normal"}
COLORS = {
    "Critical": "red",
    "High": "bright_yellow",
    "blocked": "red",
    "review": "bright_yellow",
    "running": "green",
    "done": "blue",
    "Required": "red",
    "Proposed": "bright_yellow",
    "Finding": "cyan",
    "Made": "green",
    "Involve me": "bright_yellow",
    "Keep me informed": "green",
}
PAGES = {
    "briefing": ("Chat", "attention"),
    "decisions": ("Inbox", "decision-table"),
    "tasks": ("Operations", "task-table"),
    "archive": ("Archive", "archive-table"),
    "context": ("Context", "context-table"),
}
# Pages drawn as a list on the left and a reading pane on the right.
SPLIT_PAGES = ("decisions", "tasks", "archive")
# Context stays a working page but has no tab, number key or hint; reach it with /context.
HIDDEN_PAGES = ("context",)
TAB_PAGES = [page for page in PAGES if page not in HIDDEN_PAGES]

LOGO = """
[dim]█                     █[/dim][default]                          ▄[/default]
[dim]█▀▀▀█ █▀▀▀█ ▀▀▀▀█ █▀▀▀█[/dim][default] █▀▀▀█ █   █ ▀▀▀▀█ █▀▀▀█ ▀█▀▀▀ █▀▀▀█ █▀▀▀█ █▀▀▀▀[/default]
[dim]█   █ █▀▀▀▀ █▀▀▀█ █   █[/dim][default] █   █ █   █ █▀▀▀█ █      █    █▀▀▀▀ █     ▀▀▀▀█[/default]
[dim]▀   ▀ ▀▀▀▀▀ ▀▀▀▀▀ ▀▀▀▀▀[/dim][default] ▀▀▀▀█ ▀▀▀▀▀ ▀▀▀▀▀ ▀      ▀▀▀▀ ▀▀▀▀▀ ▀     ▀▀▀▀▀[/default]
[default]                            ▀[/default]""".strip()


# Palette: terminal-native. Only ANSI names and "dim" are used, so the user's own
# theme (dark or light) decides the real colours and the background shows through.
ACCENT = "yellow"     # theme's orange/yellow: HQ marker, headings, active tab, focus
USER_BG = "on grey19"  # subtle grey highlight behind the user's messages, so they stand apart from replies
TEXT = "default"
DIM = "dim"        # meta lines, receipts, hints
ERROR = "red"
# Reply marker. U+25CF is not an emoji and has no emoji presentation, so terminals
# draw it from the text font in exactly one cell (U+23FA could fall back to a
# double-width emoji glyph and overlap the reply).
HQ_MARK = "\u25cf"
GUTTER = 2  # marker plus one space; user and HQ text start in the same column
RECEIPT_PREFIXES = ("↳", "✗", "HQ_")


class LeftHeading(Heading):
    """Headings stay left-aligned and unboxed so they read like other text."""

    def __rich_console__(self, console, options):
        text = self.text.copy()
        text.justify = "left"
        text.stylize("bold underline" if self.tag == "h1" else "bold")
        yield text


class ChatMarkdown(Markdown):
    elements: ClassVar = {**Markdown.elements, "heading_open": LeftHeading}


def agent_markdown(text):
    document = ChatMarkdown(text, code_theme="ansi_dark")
    # Keep individual log lines and delegation receipts on separate rows.
    for block in document.parsed:
        for token in block.children or ():
            if token.type == "softbreak":
                token.type = "hardbreak"
    return document


def split_receipts(text):
    body, receipts = [], []
    for line in text.splitlines():
        (receipts if line.lstrip().startswith(RECEIPT_PREFIXES) else body).append(line)
    return "\n".join(body).strip(), receipts


def marked(marker, content, style=None):
    """One conversation block: a marker gutter beside wrapping content."""
    grid = Table.grid(expand=True, padding=0)
    grid.add_column(width=len(marker.plain), no_wrap=True)
    grid.add_column(ratio=1)
    grid.add_row(marker, content)
    return Padding(grid, 0, style=style) if style else grid


def user_block(question):
    marker = Text(">".ljust(GUTTER), "bold " + DIM)
    return marked(marker, Text(question.rstrip("\n"), TEXT), style=USER_BG)


def hq_block(turn, waiting=None):
    failed = turn["status"] == "failed"
    marker = Text(HQ_MARK.ljust(GUTTER), ERROR if failed else ACCENT)
    parts = []
    if failed:
        parts.append(Text(turn["answer"] or "", ERROR))
    elif turn["answer"]:
        body, receipts = split_receipts(turn["answer"])
        if body:
            parts.append(agent_markdown(body))
        if receipts:
            parts.append(Text("\n".join(receipts), DIM))
    if turn["status"] in ("queued", "running", "stopping"):
        note = Text()
        if waiting is not None:
            waiting.append((note, turn["status"]))
        parts.append(note)
    if turn["status"] in ("sent", "failed"):
        parts.append(Text(reply_meta(turn), DIM))
    return marked(marker, Group(*parts) if parts else Text(""))


def conversation(turns, agent, waiting=None):
    """Renderables for the chat transcript, oldest turn first."""
    content = []
    for turn in reversed(turns):
        if turn["question"]:
            content += [user_block(turn["question"]), Text("")]
        else:
            content.append(Text("HQ  ·  Worker update", "dim"))
        content += [hq_block(turn, waiting), Text("")]
    return content


def motion(key, previous, position, height, end):
    half = max(1, height // 2)
    if key == "g":
        return 0 if previous == "g" else position
    if key == "G":
        return end
    delta = {"j": 1, "k": -1, "ctrl+d": half, "ctrl+u": -half}.get(key)
    if delta is not None:
        return min(end, max(0, position + delta))
    return None


def work_model(task):
    """Model and effort a task runs with, e.g. 'Opus 5.5 · low'."""
    chosen = task["launch_model"] or task["chosen_model"] or ""
    if task["reported_model"]:
        return backends.label(chosen, task["reported_model"])
    if task["launch_model"] is not None:
        return backends.label(chosen) if chosen else "OpenCode default · unreported"
    if task["attempt"] and task["status"] != "queued":
        return "Starting" if task["status"] == "running" else "Not launched"
    if task["chosen_model"]:
        return backends.label(task["chosen_model"])
    if task["attempt"] or task["route_reason"]:
        return "OpenCode default · unreported"
    if task["status"] != "queued":
        return "Unknown"
    return "Auto at dispatch" if task["complexity"] else backends.label(task["model"])


class PaneWheel:
    """Scroll the pane under the pointer without moving keyboard selection."""
    def wheel(self, event, distance):
        if event.ctrl or event.shift or not self.max_scroll_y:
            return
        event.prevent_default()
        event.stop()
        self.scroll_relative(y=distance, animate=False, immediate=True)

    def on_mouse_scroll_up(self, event):
        self.wheel(event, -3)

    def on_mouse_scroll_down(self, event):
        self.wheel(event, 3)


class ReadingPane(PaneWheel, VerticalScroll):
    pass


class Rows(PaneWheel, DataTable):
    """Single click highlights a row, double click opens it."""

    def mark_item(self, key):
        """Accent bar beside the selected title. Section labels belong to the first row in each group."""
        if key == self.marked:
            return
        if self.marked in self.labels:
            self.update_cell(self.marked, "item", self.labels[self.marked])
        self.update_cell(key, "item", reader.mark(self.labels[key]))
        self.marked = key

    def on_click(self, event):
        if event.chain == 2 and self.row_count:
            self.call_after_refresh(self.action_select_cursor)


SHORTCUTS = [
    ("Move", [
        ("h / l", "Previous / next view"), ("1–4", "Jump to a view"),
        ("j / k", "Down / up"), ("gg / G", "First / last"),
        ("Ctrl-D / Ctrl-U", "Half page down / up"), ("Enter", "Open the selected row"),
        ("/  n  N", "Find in list, next / previous"), ("Esc", "Clear search, leave prompt, close"),
        ("q", "Back / quit"),
    ]),
    ("Chat", [
        ("i", "Write a message"), ("Enter / Ctrl-J", "Send / new line"),
        ("Up / Down", "Recall earlier messages"), ("Tab", "Complete a /command"),
        ("Ctrl-X", "Stop the reply in progress"), ("Ctrl-T", "Choose the model and effort"),
        ("y", "Copy the latest reply"), ("b / m / u", "Briefing / Inbox / updates"),
        ("/clear /stop /retry", "Fresh session, stop, resend failed"),
        ("/model /task /inbox /help", "Picker, new task, Inbox, this sheet"),
        ("/usage", "Tokens and cost · t/w/m/a period · p this project / all"),
    ]),
    ("Learn thread", [
        ("i", "Message the task's own agent (waits while it runs)"),
        ("d / w / K", "Decide, inspect work, learning background"),
        ("Esc", "Back to the HQ chat"),
    ]),
    ("Views", [
        ("e", "Learn about the selected item"), ("o / n", "Create here / new task"),
        ("a", "HQ settings"),
        ("Inbox / Operations / Archive", "Mouse wheel over either pane · J/K scroll reading pane"),
        ("Finding", "w write a missing memo · Enter discuss"),
        ("Operations", "p add to inbox · s stop · x archive · v history"),
        ("Inbox", "d decide · x archive"),
        ("Archive", "r restore to Inbox or Operations · e learn"),
        ("Work details", "f pane · l watch session · y copy · s stop · r retry · d decide"),
        ("Watch session", "Read only · j/k scroll · G follow · x expand results · q back"),
        ("Forms", "Ctrl-J / Ctrl-K next / previous field · Ctrl-S save"),
    ]),
    ("Other", [
        ("Mouse", "Click tabs, buttons, counts · double-click opens a row"),
        ("Shift+drag", "Select text with your terminal"),
        ("Ctrl-Z / fg", "Suspend / resume"), ("?", "Toggle this help"),
    ]),
]


def shortcut_sheet():
    width = max(len(key) for _, rows in SHORTCUTS for key, _ in rows) + 3
    lines = []
    for section, rows in SHORTCUTS:
        lines.append(Text(section, "bold " + ACCENT))
        for key, action in rows:
            lines.append(Text(f"  {key:<{width}}", "default") + Text(action, "dim"))
        lines.append(Text(""))
    return Group(*lines[:-1])


class Shortcuts(ModalScreen):
    BINDINGS: ClassVar = [("escape,q,question_mark", "dismiss", "Back")]

    def compose(self):
        with VerticalScroll(classes="panel"):
            yield Static("Keyboard shortcuts", classes="heading")
            yield Static(shortcut_sheet(), markup=False)


def usage_tables(data, scope):
    """Rich renderables for a usage.summary() result."""

    def table(title, first, rows, label):
        grid = Table(title=title, title_justify="left", title_style="bold " + ACCENT,
                     box=None, pad_edge=False, expand=False)
        grid.add_column(first, style="default", no_wrap=True, max_width=48)
        for name in ("Calls", "Input", "Cache read", "Output", "Total", "Cost"):
            grid.add_column(name, justify="right", style="dim" if name != "Cost" else "default")
        for row in rows:
            grid.add_row(label(row), str(row["calls"] or 0),
                         *(usage.tokens_label(row[k]) for k in
                           ("input", "cache_read", "output", "tokens")),
                         usage.cost_label(row["cost"]))
        if not rows or not any(r["calls"] for r in rows):
            grid.add_row("Nothing recorded", "", "", "", "", "", "")
        return grid

    names = {"chat": "HQ chat", "learn": "Learn", "task": "Task agents"}
    periods = [{**row, "name": name} for name, row in data["periods"].items()]
    return Group(
        Text(f"Usage · {scope} · breakdowns for {data['period']}", "bold default"),
        Text("Costs are what OpenCode / Claude Code report; subscription or free models "
             "can show $0. Input excludes cache reads.\n", "dim"),
        table("Totals", "Period", periods, lambda r: r["name"]),
        Text(""),
        table("By source", "Source", data["sources"], lambda r: names.get(r["source"], r["source"])),
        Text(""),
        table("By model", "Model", data["models"], lambda r: r["model"]),
        Text(""),
        table("Most expensive tasks", "Task", data["tasks"],
              lambda r: f"#{r['id']} {memory.neutral(r['title'], 'Work')}"[:48]),
    )


class Usage(ModalScreen):
    BINDINGS: ClassVar = [("escape,q", "dismiss", "Back")]
    KEYS: ClassVar = {"t": "today", "w": "7 days", "m": "30 days", "a": "all time"}

    def __init__(self):
        super().__init__()
        self.period = "30 days"
        self.project = False

    def compose(self):
        with VerticalScroll(classes="panel"):
            yield Static("Usage    ·    t today · w 7 days · m 30 days · a all · p project/all · q back",
                         classes="heading")
            yield Static("Loading…", id="usage-body", markup=False)

    async def on_mount(self):
        await self.load()

    async def load(self):
        body = self.query_one("#usage-body", Static)
        try:
            data = await self.app.write("usage", period=self.period, project=self.project)
        except (OSError, ValueError, sqlite3.Error) as exc:
            body.update(Text(str(exc), "red"))
            return
        body.update(usage_tables(data, "this project" if self.project else "all projects"))

    async def on_key(self, event):
        if event.key in self.KEYS:
            self.period = self.KEYS[event.key]
        elif event.key == "p":
            self.project = not self.project
        else:
            return
        event.stop()
        await self.load()


class Find(ModalScreen):
    BINDINGS: ClassVar = [("escape", "dismiss", "Cancel")]

    def compose(self):
        with Vertical(classes="panel"):
            yield Input(placeholder="/ Find in current view")

    def on_input_submitted(self, event):
        event.stop()
        self.dismiss(event.value.strip())


class Updates(ModalScreen):
    BINDINGS: ClassVar = [("escape,q", "dismiss", "Back")]

    def compose(self):
        with Vertical(classes="panel"):
            yield Static("Notifications    ·    Enter to inspect task", classes="heading")
            yield Rows(id="notifications", cursor_type="row", show_header=False)

    def on_mount(self):
        table = self.query_one(DataTable)
        table.add_column("Updates", width=max(20, int(self.app.size.width * .9) - 7))
        self.items = self.app.rows("""SELECT * FROM notices WHERE task_id IS NULL OR task_id IN
                                   (SELECT id FROM tasks WHERE deleted=0) ORDER BY id DESC LIMIT 100""")
        for row in self.items:
            table.add_row(Text(f"{row['created'][5:16]}  {memory.neutral(row['message'], 'Update · inspect work')}"))
        if not self.items:
            table.add_row("No updates yet")

    def on_key(self, event):
        table = self.query_one(DataTable)
        if event.key in ("j", "k"):
            table.move_cursor(
                row=max(0, min(table.row_count - 1, table.cursor_row + (1 if event.key == "j" else -1)))
            )

    def on_data_table_row_selected(self, event):
        event.stop()
        if self.items:
            self.dismiss(self.items[event.cursor_row]["task_id"])


class ModelPicker(ModalScreen):
    BINDINGS: ClassVar = [
        ("escape", "dismiss", "Cancel"),
        Binding("down", "move(1)", "Next", priority=True),
        Binding("up", "move(-1)", "Previous", priority=True),
    ]

    def __init__(self, heading, current, directory, default="OpenCode default"):
        super().__init__()
        self.heading, self.current, self.directory = heading, current, directory
        self.default = default
        self.models = []

    def compose(self):
        with Vertical(classes="panel"):
            yield Label(self.heading, classes="heading", markup=False)
            current = backends.label(self.current) if self.current else self.default
            yield Label("Current: " + current, markup=False)
            yield Input(placeholder="Search or enter provider/model#effort")
            yield OptionList()
            yield Static("Loading models…", id="model-help")

    def on_mount(self):
        self.filter_models("")
        self.run_worker(self.load_models())

    async def load_models(self):
        if self.app.cloud:
            try:
                self.models = await self.app.cloud.request("models", directory=str(self.directory))
            except (OSError, ValueError) as exc:
                self.query_one("#model-help", Static).update(Text(str(exc)))
                return
        else:
            self.models = await asyncio.to_thread(available_models, Path(self.directory).expanduser())
        self.filter_models(self.query_one(Input).value)
        self.query_one("#model-help", Static).update(
            "↑ ↓ select   Enter apply   Esc cancel"
            if self.models
            else "No models listed. Enter an exact ID or Esc to cancel."
        )

    def on_input_changed(self, event):
        self.filter_models(event.value)

    def filter_models(self, query):
        query = query.strip()
        values = dict.fromkeys([self.current, *self.models])
        self.matches = [m for m in values if m and query.lower() in m.lower()]
        if not query:
            self.matches.insert(0, "")
        elif not self.matches:
            try:
                self.matches.append(store.model_id(query))
            except ValueError:
                pass
        options = self.query_one(OptionList)
        options.clear_options().add_options([self.option(m) for m in self.matches])
        if self.matches:
            options.highlighted = self.matches.index(query) if query in self.matches else 0

    def option(self, model):
        if not model:
            return Text(self.default)
        if not backends.is_claude(model):
            return Text(model)
        name = backends.model_name(model)
        if backends.split(model)[1]:
            name = backends.label(model)
        return Text.assemble(name, ("  " + model, "dim"))

    def choose(self, model):
        """Claude Code models without an effort ask for one; the rest apply as chosen."""
        if not backends.is_claude(model) or backends.split(model)[1]:
            self.dismiss(model)
            return
        current = backends.effort(self.current) if backends.is_claude(self.current) else ""

        def apply(level):
            if level is not None:
                self.dismiss(backends.with_effort(model, level))

        self.app.push_screen(EffortPicker(backends.model_name(model), current), apply)

    def action_move(self, step):
        options = self.query_one(OptionList)
        if self.matches:
            options.highlighted = ((options.highlighted or 0) + step) % len(self.matches)

    def on_input_submitted(self, event):
        event.stop()
        index = self.query_one(OptionList).highlighted
        if self.matches and index is not None:
            self.choose(self.matches[index])

    def on_option_list_option_selected(self, event):
        self.choose(self.matches[event.option_index])


class EffortPicker(ModalScreen):
    """Second step of choosing a Claude Code model: its effort, medium unless changed."""

    BINDINGS: ClassVar = [("escape", "dismiss", "Cancel")]

    def __init__(self, name, current=""):
        super().__init__()
        self.model_name, self.current = name, current or backends.DEFAULT_EFFORT

    def compose(self):
        with Vertical(classes="panel"):
            yield Label(f"{self.model_name} · Effort", classes="heading", markup=False)
            yield OptionList(*[
                level + ("  (default)" if level == backends.DEFAULT_EFFORT else "")
                for level in backends.EFFORTS
            ])
            yield Static("↑ ↓ select   Enter apply   Esc cancel")

    def on_mount(self):
        options = self.query_one(OptionList)
        options.highlighted = backends.EFFORTS.index(self.current) \
            if self.current in backends.EFFORTS else backends.EFFORTS.index(backends.DEFAULT_EFFORT)
        options.focus()

    def on_option_list_option_selected(self, event):
        self.dismiss(backends.EFFORTS[event.option_index])


COMMANDS = {
    "/run": "Follow up with isolated edits · /run <goal>",
    "/clear": "Start fresh: hide this thread and begin a new session",
    "/stop": "Stop the reply in progress",
    "/retry": "Resend your last failed message",
    "/model": "Choose the chat model and effort",
    "/task": "New task form",
    "/inbox": "Open Inbox",
    "/usage": "Tokens and cost by model, chat and task",
    "/help": "Keyboard shortcuts",
}


def when(timestamp):
    """SQLite UTC time to local HH:MM."""
    try:
        moment = datetime.fromisoformat(timestamp).replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return ""
    return moment.astimezone().strftime("%H:%M")


def reply_meta(turn):
    model = backends.label(turn.get("chosen_model") or "", turn.get("reported_model") or "")
    spent = usage.brief(turn.get("tokens"), turn.get("cost"))
    return " · ".join(filter(None, [model, when(turn.get("replied")), spent]))


class Prompt(TextArea):
    BINDINGS: ClassVar = [
        Binding("ctrl+t", "app.model", "Choose model", priority=True),
        Binding("enter", "submit", "Send", priority=True),
        Binding("ctrl+j,shift+enter", "newline", "New line", priority=True),
        Binding("tab", "complete", "Complete command", priority=True),
        Binding("up", "history(1)", "Previous message", priority=True),
        Binding("down", "history(-1)", "Next message", priority=True),
        Binding("ctrl+x", "app.stop_reply", "Stop reply", priority=True),
        ("escape", "leave", "Back"),
    ]
    recalled = -1

    async def action_submit(self):
        await self.app.submit_prompt()

    def matches(self):
        text = self.text
        if not text.startswith("/") or " " in text or "\n" in text:
            return []
        return [c for c in COMMANDS if c.startswith(text)]

    def action_complete(self):
        found = self.matches()
        if found:
            self.load_text(found[0])
            self.move_cursor(self.document.end)
        else:
            self.screen.focus_next()

    def action_history(self, step):
        """Up/Down recall earlier messages when the prompt is empty or showing one."""
        row = self.cursor_location[0]
        browsing = self.recalled >= 0 or not self.text
        edge = row == 0 if step > 0 else row == self.document.line_count - 1
        if not (browsing and edge):
            (self.action_cursor_up if step > 0 else self.action_cursor_down)()
            return
        past = self.app.sent_messages()
        index = self.recalled + step
        if index < 0:
            self.recalled = -1
            self.load_text("")
        elif index < len(past):
            self.recalled = index
            self.load_text(past[index])
            self.move_cursor(self.document.end)

    def on_text_area_changed(self, event):
        if self.recalled >= 0 and self.text not in self.app.sent_messages():
            self.recalled = -1
        found = self.matches()
        hint = self.screen.query_one("#slash", Static)
        hint.display = bool(found)
        hint.update(Text("\n".join(f"{c:<8} {COMMANDS[c]}" for c in found), "dim")
                    + Text("   Tab completes", "dim"))

    def action_newline(self):
        self.replace("\n", *sorted(self.selection), maintain_selection_offset=False)

    def on_focus(self):
        self.screen.query_one("#mode", Static).update("INSERT")

    def on_blur(self):
        self.screen.query_one("#mode", Static).update("NORMAL")

    def action_leave(self):
        self.app.focus_page("briefing")


class Form(ModalScreen):
    AUTO_FOCUS = "Input, TextArea, Select"
    BINDINGS: ClassVar = [
        ("escape", "dismiss", "Cancel"),
        ("ctrl+s", "save", "Save"),
        Binding("ctrl+t", "model", "Choose model", priority=True),
        Binding("ctrl+j", "focus_next", "Next field", priority=True),
        Binding("ctrl+k", "focus_previous", "Previous field", priority=True),
    ]

    def action_focus_next(self):
        self.focus_next()

    def action_model(self):
        if not self.query("#model"):
            return
        field = self.query_one("#model", Input)
        task = bool(self.query("#directory"))
        directory = (
            self.query_one("#directory", Input).value if task else self.app.directory
        )

        def apply(model):
            if model is not None:
                field.value = model
                field.focus()

        self.app.push_screen(
            ModelPicker(
                self.heading + " · Model",
                field.value,
                directory,
                "Automatic routing" if task else "OpenCode default",
            ),
            apply,
        )

    def action_focus_previous(self):
        self.focus_previous()

    def __init__(self, title, fields, save):
        super().__init__()
        self.heading, self.fields, self.save = title, fields, save

    def compose(self):
        with Vertical(classes="panel"):
            yield Label(self.heading, classes="heading", markup=False)
            with VerticalScroll():
                for key, label, value, kind in self.fields:
                    yield Label(label, markup=False)
                    if kind is None:
                        yield Static(value, markup=False, classes="history")
                    elif isinstance(kind, list):
                        yield Select(kind, value=value, allow_blank=False, id=key)
                    elif kind:
                        yield TextArea(value, id=key, tab_behavior="focus")
                    else:
                        yield Input(value, id=key)
            yield Static("", id="error", markup=False)
            with Horizontal():
                yield Button("Save  ^S", id="save", variant="primary")
                yield Button("Cancel  Esc", id="cancel")

    async def on_button_pressed(self, event):
        event.stop()
        if event.button.id == "save":
            await self.action_save()
        else:
            self.dismiss()

    async def action_save(self):
        values = {}
        for key, _, _, kind in self.fields:
            if kind is None:
                continue
            widget = self.query_one(f"#{key}")
            value = widget.text if isinstance(widget, TextArea) else widget.value
            values[key] = value.strip() if isinstance(value, str) else value
        try:
            await self.save(values)
        except (ValueError, sqlite3.Error, OSError) as exc:
            self.query_one("#error", Static).update(str(exc))
            return
        self.dismiss(True)


TOOL_MARK = "green"  # Claude Code draws tool calls with a green dot
BACKEND_LABELS = {
    "claude": "Claude Code stream-json",
    "claude-translated": "Claude Code summary log",
    "opencode": "OpenCode JSON events",
}
LINE_CAP = 400       # collapsed characters per displayed line
RERENDER_CAP = 1500  # items redrawn after a resize or expand toggle


def clip(text, lines, expanded):
    """(shown text, hidden line count). Collapsed output keeps the first few lines."""
    rows = text.rstrip("\n").splitlines() or [""]
    if expanded:
        return "\n".join(rows), 0
    shown = [row if len(row) <= LINE_CAP else row[:LINE_CAP - 1] + "…" for row in rows[:lines]]
    return "\n".join(shown), max(0, len(rows) - lines)


def tool_label(item, expanded=False):
    data = item.get("input")
    key = session.primary_key(data)
    label = Text(str(item.get("name") or "Tool"), "bold " + TEXT)
    if key is not None:
        first = (data[key].splitlines() or [""])[0]
        if not expanded and len(first) > 120:
            first = first[:119] + "…"
        label.append(f"({first})", TEXT)
    elif isinstance(data, dict) and isinstance(data.get("title"), str):
        label.append(f"({data['title']})", TEXT)
    return label, key


def tool_block(item, expanded):
    label, key = tool_label(item, expanded)
    lines = [label]
    data = item.get("input")
    if isinstance(data, dict):
        for name, value in data.items():
            value = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
            if name == key and "\n" not in value and (expanded or len(value) <= 120):
                continue
            if name == "title" and key is None:
                continue
            rows = value.splitlines() or [""]
            if expanded:
                shown = value
            else:
                shown = rows[0][:session.INPUT_PREVIEW]
                if len(rows) > 1 or len(rows[0]) > session.INPUT_PREVIEW:
                    shown += f" … (+{len(value) - len(shown)} chars)"
            lines.append(Text(f"{name}: ", DIM) + Text(shown, "default"))
    elif data is not None:
        lines.append(Text(str(data), "default"))
    return marked(Text("● ", TOOL_MARK), Group(*lines))


def session_item(item, expanded=False):
    """Render one transcript item in Claude Code's terminal style."""
    kind = item["kind"]
    if kind == "text":
        return marked(Text("● ", TEXT), agent_markdown(item["text"]))
    if kind == "tool":
        return tool_block(item, expanded)
    if kind == "result":
        text = item.get("text") or ""
        style = ERROR if item.get("error") else "default"
        if text.strip():
            body, hidden = clip(text, session.PREVIEW_LINES, expanded)
            content = Text(body, style)
            if hidden:
                content.append(f"\n… +{hidden} lines (x to expand)", DIM)
        else:
            content = Text("(No output)", DIM)
        call = item.get("call")
        if call and not item.get("adjacent"):
            # Parallel calls: name the call this result belongs to.
            label = tool_label(call)[0]
            label.stylize(DIM)
            content = Group(label, content)
        return marked(Text("  ⎿  ", DIM), content)
    if kind == "thinking":
        body, hidden = clip(item["text"], session.PREVIEW_LINES, expanded)
        content = Text(body, DIM + " italic")
        if hidden:
            content.append(f"\n… +{hidden} lines (x to expand)", DIM)
        return marked(Text("✻ ", DIM), content)
    if kind == "error":
        return marked(Text("● ", ERROR), Text(item["text"], ERROR))
    if kind == "user":
        body, hidden = clip(item["text"], session.PREVIEW_LINES * 2, expanded)
        content = Text(body, TEXT)
        if hidden:
            content.append(f"\n… +{hidden} lines (x to expand)", DIM)
        return marked(Text(">".ljust(GUTTER), "bold " + DIM), content, style=USER_BG)
    if kind == "attempt":
        return Text(f"── {item['text']} ──", ACCENT)
    return Text(item.get("text", ""), DIM)


class SessionView(ModalScreen):
    """Strictly read-only, live transcript of a task's agent session.

    It only reads the event stream HQ already captured to disk (or the same file through the
    cloud bridge). It never launches, attaches to, resumes or writes to the agent session;
    taking over stays Stop, then Session in work details.
    """

    BINDINGS: ClassVar = [("escape,q,l", "dismiss", "Back")]
    previous = ""

    def __init__(self, tid):
        super().__init__()
        self.tid = tid
        self.position = None
        self.source = None
        self.kind = self.note = self.path = ""
        self.transcript = session.Transcript()
        self.expanded = False
        self.busy = False
        self.width = 0
        self.error = ""
        self.follow = True  # stick to the newest event until the reader scrolls up

    def compose(self):
        with Vertical(classes="panel", id="session"):
            yield Static(id="session-head", markup=False)
            yield RichLog(id="session-log", wrap=True, markup=False, highlight=False, min_width=1,
                          auto_scroll=False)
            yield Static(Text("Read only · j/k scroll · G follow · x expand · q back · "
                              "take over: Stop, then Session", DIM), id="session-hint")

    def on_mount(self):
        self.query_one("#session-log").focus()
        self.set_interval(0.5, self.poll)
        self.call_after_refresh(self.poll)

    @property
    def pane(self):
        return self.query_one("#session-log", RichLog)

    def stick(self):
        if self.follow:
            self.call_after_refresh(self.pane.scroll_end, animate=False, immediate=True)

    def add(self, item):
        adjacent = item["kind"] == "result" and item.get("adjacent")
        if not adjacent and (self.pane.lines or self.pane._deferred_renders):
            self.pane.write(Text(""), scroll_end=False)
        self.pane.write(session_item(item, self.expanded), expand=True, scroll_end=False)

    def rerender(self):
        log = self.pane
        log.clear()
        self.width = log.scrollable_content_region.width
        items = self.transcript.items
        if len(items) > RERENDER_CAP:
            log.write(Text(f"… {len(items) - RERENDER_CAP} earlier events not redrawn", DIM))
        for item in items[-RERENDER_CAP:]:
            self.add(item)
        self.stick()

    def on_resize(self, _event):
        self.call_after_refresh(self.check_width)

    def check_width(self):
        if self.transcript.items and self.pane.scrollable_content_region.width != self.width:
            self.rerender()

    def update_head(self, task):
        head = Text(f"Session · #{self.tid} · ", ACCENT)
        head.append(f"{task['status']}", COLORS.get(task["status"], "dim"))
        head.append(" · read only", DIM)
        head.append(" · following" if self.follow else " · paused, G to follow", DIM)
        head.append(f"\n{BACKEND_LABELS.get(self.kind, 'Waiting for a source')}", DIM)
        if self.path:
            head.append(f" · {self.path}", DIM)
        if not self.transcript.items:
            waiting = task["status"] in ("queued", "running", "stopping")
            head.append("\nWaiting for events…" if waiting else "\nNo session events captured.", TEXT)
        if self.note:
            head.append(f"\nGap: {self.note}", "bright_yellow")
        if self.error:
            head.append(f"\n{self.error}", ERROR)
        self.query_one("#session-head", Static).update(head)

    async def poll(self):
        if self.busy:
            return
        self.busy = True
        task = None
        try:
            rows = self.app.rows("SELECT * FROM tasks WHERE id=?", (self.tid,))
            if not rows:
                return
            task = rows[0]
            if self.app.cloud:
                chunk = await self.app.cloud.request("session", task=self.tid, offset=self.position)
            else:
                chunk = await asyncio.to_thread(session.chunk_for, task, self.position)
            self.error = ""
            source = (chunk["path"], chunk["kind"])
            if source != self.source or chunk["reset"]:
                fresh = self.source is None and not chunk["reset"]
                self.source, self.kind, self.note, self.path = (
                    source, chunk["kind"], chunk["note"], chunk["path"])
                if not fresh:  # a new attempt switched backend, or the file was replaced
                    self.transcript = session.Transcript()
                    self.pane.clear()
                    self.position = None
                    return
            self.position = chunk["offset"]
            for line in chunk["lines"]:
                for item in self.transcript.feed(line, self.kind):
                    self.add(item)
            if len(self.transcript.items) > 4 * RERENDER_CAP:
                del self.transcript.items[: -2 * RERENDER_CAP]
            self.update_head(task)
            # Layout can grow after a batch (header lines, wrapping), so re-pin each poll.
            if chunk["lines"] or self.pane.scroll_y < self.pane.max_scroll_y:
                self.stick()
        except (OSError, ValueError, KeyError) as exc:
            self.error = str(exc)
            if task:
                self.update_head(task)
        finally:
            self.busy = False

    def on_key(self, event):
        log = self.pane
        if event.key == "x":
            self.expanded = not self.expanded
            self.rerender()
            return
        y = motion(event.key, self.previous, log.scroll_y, log.size.height, log.max_scroll_y)
        self.previous = event.key
        if y is not None:
            event.stop()
            event.prevent_default()
            log.scroll_to(y=y, animate=False, immediate=True)
            self.follow = event.key == "G" or y >= log.max_scroll_y
            self.stick()

    def on_mouse_scroll_up(self, _event):
        self.follow = False

    def on_mouse_scroll_down(self, _event):
        self.call_after_refresh(self.check_bottom)

    def check_bottom(self):
        self.follow = self.pane.scroll_y >= self.pane.max_scroll_y


class Detail(ModalScreen):
    BINDINGS: ClassVar = [("escape,q", "dismiss", "Back")]
    previous = ""
    output = None

    def on_key(self, event):
        overview = self.query_one("#overview", VerticalScroll)
        log = self.query_one("#log", VerticalScroll)
        if event.key == "f":
            (log if overview.has_focus else overview).focus()
            return
        if event.key == "l":
            # Consume the key so the new screen's own "l" (back) can't see it too.
            event.stop()
            event.prevent_default()
            self.call_after_refresh(self.watch)
            return
        if event.key == "y":
            summary = str(self.query_one("#summary", Static).renderable)
            self.app.copy_text(summary if overview.has_focus else self.output or "")
            return
        action = {"s": "stop", "r": "retry", "d": "decide", "e": "learn"}.get(event.key)
        if action:
            button = self.query_one("#" + action, Button)
            if button.display:
                button.press()
            return
        area = overview if overview.has_focus else log
        y = motion(event.key, self.previous, area.scroll_y, area.content_size.height, area.max_scroll_y)
        self.previous = event.key
        if y is not None:
            event.stop()
            event.prevent_default()
            area.scroll_to(y=y, animate=False, immediate=True)

    def __init__(self, tid):
        super().__init__()
        self.tid = tid

    def compose(self):
        with Vertical(classes="panel", id="detail"):
            with VerticalScroll(id="overview"):
                yield Static(id="summary", markup=False)
            with VerticalScroll(id="log"):
                yield Static(id="evidence", markup=False)
            with Horizontal():
                for key, label in [
                    ("learn", "Learn e"),
                    ("accept", "Accept"),
                    ("stop", "Stop s"),
                    ("retry", "Retry r"),
                    ("decide", "Decide d"),
                    ("watch", "Watch l"),
                    ("open", "Session"),
                    ("editor", "Editor"),
                    ("close", "Back q"),
                ]:
                    yield Button(label, id=key, variant="primary" if key == "accept" else "default")

    def on_mount(self):
        self.reload_task()
        self.query_one("#log").focus()
        self.set_interval(2, self.reload_task)

    def reload_task(self):
        t = self.app.rows(
            """SELECT t.*,a.name,a.model FROM tasks t
               JOIN agents a ON a.id=t.agent_id WHERE t.id=?""",
            (self.tid,),
        )[0]
        if t["worktree"]:
            t = dict(t, directory=t["worktree"])
        self.record = t
        state = t["status"]
        decisions = self.app.rows(
            """SELECT * FROM decisions WHERE task_id=?
               ORDER BY answer!='',kind='Proposed',id DESC""", (self.tid,)
        )
        questions = [d for d in decisions if not d["answer"]]
        self.pending = questions[0] if questions else None
        paused = self.pending and self.pending["kind"] == "Required"
        agent = t["assigned"] or (f"Agent #{self.tid}" if t["complexity"] else t["name"])
        summary = Text(f"#{self.tid} · {state} · ", COLORS.get(state, "dim"))
        summary.append(f"{agent} · {work_model(t)}\n", "bold default")
        if paused:
            question = memory.decision_question(self.pending)
            summary.append(f"Required #{self.pending['id']} · {question}\n", "red")
        elif t["note"]:
            summary.append(f"Result · {memory.neutral_lines(t['note'])}\n", "bright_yellow")
        elif t["activity"]:
            summary.append(f"Activity · {memory.neutral_lines(t['activity'])}\n", "green")
        summary.append(memory.neutral(t["title"], "Work") + "\n", "bold default")
        parents = self.app.rows("""SELECT p.id,p.status FROM dependencies d JOIN tasks p ON p.id=d.parent
                                WHERE d.task_id=? ORDER BY p.id""", (self.tid,))
        mode = "read only" if t["read_only"] else "exclusive"
        reason = t["route_reason"] or ("explicit request" if t["chosen_model"] else "auto at dispatch")
        summary.append(f"{mode} · {t['complexity'] or 'legacy'} · "
                       f"{reason if t['complexity'] else 'saved setting'}\n")
        if t["launch_model"] is not None:
            cli = t["launch_model"] or "default"
            if backends.is_claude(cli):
                cli += f" · effort {backends.effort(cli)}"
            summary.append(f"Attempt {t['attempt']} · CLI: {cli}"
                           f" · Reported: {t['reported_model'] or 'unknown'}\n")
        if t["worktree"]:
            summary.append(f"Isolated branch  hq/task-{t['verify_task'] or self.tid}\n", ACCENT)
        if spent := usage.brief(t["tokens"], t["cost"]):
            summary.append(f"Usage: {spent} (all attempts)\n")
        summary.append(f"{t['directory']} · {t['updated']} UTC\n", "dim")
        if parents:
            summary.append("Depends on: " + ", ".join(f"#{p['id']} {p['status']}" for p in parents) + "\n")
        cloud = self.app.cloud
        path = f"{cloud.home}/logs/task-{self.tid}.log" if cloud else log_path(self.tid)
        summary.append(f"Session: {t['session'] or '—'}\nLog: {path}\n", "dim")
        summary.append("Criteria · " + memory.neutral_lines(t["criteria"]), "default")
        for row in decisions:
            if paused and row == self.pending:
                continue
            question = memory.decision_question(row)
            label = f"\n{row['kind']} #{row['id']} · {question}"
            if row["answer"]:
                label += f" → {row['answer']} · {row['source']}"
            summary.append(label, COLORS.get(row["kind"], "default"))
        for item in self.app.rows("SELECT * FROM findings WHERE task_id=? ORDER BY id DESC", (self.tid,)):
            summary.append(f"\nFinding #{item['id']} · {memory.neutral(item['message'])}", "cyan")
            if item.get("memo"):
                summary.append("\n" + item["memo"])
        self.query_one("#summary", Static).update(summary)
        self.query_one("#summary").tooltip = str(path)
        area = self.query_one("#log", VerticalScroll)
        output = cloud.logs.get(self.tid, "Loading output…") if cloud else evidence(self.tid)
        output = memory.neutral_lines(output) or "No neutral excerpt available. See raw log."
        if output == "Waiting for output…" and state not in ("running", "queued", "stopping"):
            output = "No additional output."
        if self.output != output:
            self.output = output
            follow = area.scroll_y >= area.max_scroll_y
            self.query_one("#evidence", Static).update(agent_markdown(output))
            if follow:
                self.call_after_refresh(area.scroll_end, animate=False)
        self.query_one("#accept").display = state == "review"
        self.query_one("#stop").display = state in ("queued", "running")
        self.query_one("#retry").display = not paused and state in ("review", "blocked", "done")
        self.query_one("#decide").display = bool(self.pending)
        self.query_one("#watch").display = t["launch_model"] is not None or state in (
            "running", "stopping")
        self.query_one("#open").display = bool(t["session"]) and state not in (
            "running",
            "stopping",
            "queued",
        )

    def watch(self):
        """Read-only live session view. Never resumes or attaches to the agent."""
        self.app.push_screen(SessionView(self.tid))

    async def on_button_pressed(self, event):
        event.stop()
        action = event.button.id
        t = self.record
        try:
            if action == "watch":
                self.watch()
                return
            if action == "learn":
                topic = f"decision:{self.pending['id']}" if self.pending else f"task:{self.tid}"
                self.dismiss(("learn", topic))
                return
            if action == "decide":
                self.dismiss(-self.pending["id"])
                return
            if action == "retry":
                self.dismiss(self.tid)
                return
            if action in ("editor", "open"):
                cmd = (
                    shlex.split(os.environ.get("EDITOR") or "nvim") + [t["directory"]]
                    if action == "editor"
                    else backends.resume_command(t)
                )
                cloud = self.app.cloud
                if cloud:
                    cmd = cloud.interactive(t, action == "editor")
                with self.app.suspend():
                    process = await asyncio.create_subprocess_exec(
                        *cmd, cwd=None if cloud else t["directory"]
                    )
                    if code := await process.wait():
                        raise subprocess.CalledProcessError(code, cmd)
                return
            if action == "accept":
                await self.app.write("transition", id=self.tid, status="done", note="Evidence accepted.")
            elif action == "stop":
                await self.app.write("transition", id=self.tid, status="stop", note="Paused by operator.")
            self.dismiss()
        except (ValueError, OSError, subprocess.CalledProcessError) as exc:
            self.query_one("#summary", Static).update(Text(str(exc), "red"))


SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
PULSE = ("dim yellow", "yellow", "bold yellow", "yellow")


class HQ(App):
    TITLE = "Headquarters"
    CSS_PATH = "ui.tcss"
    BINDINGS: ClassVar = [
        ("i", "prompt", "Compose"),
        ("ctrl+t", "model", "Choose model"),
        ("a", "settings", "HQ settings"),
        ("q", "quit", "Quit"),
        Binding("ctrl+c", "safe_copy", "Copy", priority=True),
        Binding("ctrl+z", "suspend_process", "Suspend", priority=True),
    ]
    previous = ""
    search = ""

    def __init__(self, *, cloud=None):
        # ansi_color keeps ANSI colours as-is, so `ansi_default` in ui.tcss is sent
        # as the terminal's own background instead of a hardcoded fill.
        super().__init__(ansi_color=True)
        self.cloud = cloud
        self.rows = cloud.rows if cloud else store.rows
        self.directory = cloud.directory if cloud else os.getcwd()
        self.feedback = ""
        self.drafts = {}

    def action_safe_copy(self):
        if isinstance(self.focused, (Input, TextArea)) and self.focused.selected_text:
            self.focused.action_copy()

    async def write(self, action, **data):
        if self.cloud:
            return await self.cloud.request(action, **data)
        return bridge.perform(action, data)

    async def sync_cloud(self):
        while self.is_running:
            tid = self.screen.tid if isinstance(self.screen, Detail) else None
            try:
                await self.cloud.request(tid=tid)
            except (OSError, ValueError):
                self.action_refresh_data()
                await asyncio.sleep(3)
                continue
            if isinstance(self.screen, Detail) and self.screen.tid == tid:
                self.screen.reload_task()
            else:
                self.action_refresh_data()
            await asyncio.sleep(0.7)

    def status_message(self, message):
        self.feedback = message
        self.query_one("#stats").display = False
        self.query_one("#directory-label", Static).update(Text(message, ACCENT))

    def start_chat_worker(self, error=None):
        if not self.cloud:
            try:
                ensure_worker()
            except OSError as exc:
                message = f"Message queued. Start worker: {exc}"
                (error or self.status_message)(message)

    def compose(self):
        with TabbedContent():
            for i, (page, (title, table)) in enumerate(PAGES.items(), 1):
                with TabPane(f"{i} {title}", id=page):
                    if page == "briefing":
                        with Vertical(id="chat-column"):
                            with Horizontal(id="thread-bar"):
                                yield Static(id="thread-title", markup=False)
                                yield Button("× HQ", id="leave-thread")
                            with VerticalScroll(id="conversation"):
                                yield Static(id="transcript", markup=False)
                                yield Static(id="latest", markup=False)
                            with Vertical(id="welcome"):
                                yield Static(LOGO, id="logo")
                                with Horizontal(id="learn-chips"):
                                    for mode, label in study.CHIPS:
                                        yield Button(label, id=f"lesson-{mode}")
                                with Vertical(id="composer"):
                                    with Horizontal(id="input-row"):
                                        yield Static(">", id="caret")
                                        yield Prompt(id="prompt", soft_wrap=True, tab_behavior="focus")
                                    yield Static(id="slash", markup=False)
                                    yield Static(id="role")
                        yield Static("Inbox  [dim]↵ open   e learn   x archive   2 all[/]", id="attention-title")
                    else:
                        yield Static(title, classes="heading", id=f"head-{page}")
                    if page in SPLIT_PAGES:
                        with Horizontal(classes="split", id=f"split-{page}"):
                            yield Rows(id=table, cursor_type="row", show_header=False)
                            yield Static(id=f"empty-{page}", classes="empty")
                            with ReadingPane(id=f"reader-{page}", classes="reader", can_focus=False):
                                yield Static(id=f"copy-{page}", markup=False)
                        yield Static(id=f"hints-{page}", classes="hints")
                        continue
                    yield Rows(id=table, cursor_type="row", show_header=page != "briefing")
                    yield Static(id=f"empty-{page}", classes="empty")
                    if page == "briefing":
                        yield Static("Recent activity", id="recent")
                        yield Static(id="feed", markup=False)
                    else:
                        with Horizontal():
                            yield Button("Add context", id="new-context", variant="primary")
                            yield Button("Edit ↵", id="edit-context")
                            yield Button("Archived", id="toggle-context")
        with Horizontal(id="statusline"):
            yield Static("NORMAL", id="mode", markup=False)
            yield Static(id="directory-label", markup=False)
            yield Static(id="stats")

    def on_mount(self):
        self.cache = {}
        self.role_id = None
        self.thread = None
        self.topic = ""
        self.topic_finding = None
        self.subject = (None, None)
        self.latest_reply = ""
        self.query_one("#slash").display = False
        for page in HIDDEN_PAGES:
            self.query_one(TabbedContent).hide_tab(page)
        # Back from Ctrl+Z / fg or an editor: the terminal was cleared, so repaint everything.
        self.app_resume_signal.subscribe(self, self.redraw)
        self.briefing = False
        self.archived = False
        self.history = False
        self.previews = {}
        self.ages = {}
        self.archived_tasks = {}
        self.board = self.screen
        self.action_refresh_data()
        self.focus_page("briefing")
        if self.cloud:
            self.run_worker(self.sync_cloud(), name="VPS sync")
        else:
            self.set_interval(2, lambda: self.is_running and self.action_refresh_data())
            self.set_interval(0.5, lambda: self.is_running and self.refresh_chat())

    def redraw(self, _app=None):
        def paint():
            for screen in self.screen_stack:
                screen.refresh(layout=True, repaint=True)
            self.refresh(layout=True, repaint=True)

        self.call_after_refresh(paint)

    def copy_text(self, text):
        if text.strip():
            self.copy_to_clipboard(text)
            self.notify("Copied", timeout=2)

    def action_goto(self, page):
        if self.screen is self.board:
            self.query_one(TabbedContent).active = page
            self.focus_page(page)

    def action_briefing(self):
        if self.screen is self.board:
            self.leave_topic()
            self.query_one(TabbedContent).active = "briefing"
            self.briefing = not self.briefing
            self.thread = None
            self.refresh_chat()
            self.focus_page("briefing")

    def action_shortcuts(self):
        if self.screen is self.board:
            self.push_screen(Shortcuts())

    def on_resize(self, event):
        if hasattr(self, "board"):
            self.call_after_refresh(self.action_refresh_data)

    async def on_key(self, event):
        if self.feedback:
            self.board.query_one("#stats").display = True
            self.board.query_one("#directory-label", Static).update("")
        self.feedback = ""
        if self.screen is not self.board or isinstance(self.focused, (Input, TextArea)):
            return
        key = event.key
        tabs = self.query_one(TabbedContent)
        page = tabs.active
        table = self.query_one("#" + PAGES[page][1], DataTable)
        previous = self.previous
        self.previous = key
        row = motion(key, previous, table.cursor_row, table.size.height, table.row_count - 1)
        conversation = self.query_one("#conversation")
        if page in SPLIT_PAGES and key in ("J", "K"):
            pane = self.query_one("#reader-" + page, VerticalScroll)
            pane.scroll_relative(y=(1 if key == "J" else -1) * max(1, pane.size.height // 2), animate=False)
            return
        if page == "decisions" and key == "w":
            finding = self.findings.get(self.selected_key(page))
            if finding and not finding.get("memo"):
                try:
                    await self.write("memo", finding=finding["id"])
                    self.start_chat_worker()
                    self.action_refresh_data()
                except (OSError, ValueError, sqlite3.Error) as exc:
                    self.status_message(str(exc))
            return
        if page == "briefing" and conversation.display:
            y = motion(
                key, previous, conversation.scroll_y, conversation.size.height, conversation.max_scroll_y
            )
            if y is not None:
                conversation.scroll_to(y=y, animate=False, immediate=True)
                return
        if page == "briefing" and key == "y":
            self.copy_text(self.latest_reply)
            return
        if page == "briefing" and self.topic and (key in study.KEYS or key == "escape"):
            event.stop()
            event.prevent_default()
            if key == "escape" and self.search:
                self.clear_search()
            elif key == "escape":
                self.leave_topic()
            else:
                await self.thread_action(study.KEYS[key])
            return
        if key in [str(n) for n in range(1, len(TAB_PAGES) + 1)]:
            tabs.active = TAB_PAGES[int(key) - 1]
        elif key in ("h", "l"):
            pages = TAB_PAGES
            at = pages.index(page) if page in pages else 0
            tabs.active = pages[(at + (1 if key == "l" else -1)) % len(pages)]
        elif row is not None and table.row_count:
            table.focus()
            table.move_cursor(row=row, animate=False)
        elif key == "m":
            tabs.active = "decisions"
            self.focus_page("decisions")
        elif key == "u":
            self.push_screen(Updates(), self.open_notice)
        elif key == "b":
            self.leave_topic()
            tabs.active = "briefing"
            self.briefing = page != "briefing" or not self.briefing
            self.thread = None
            self.refresh_chat()
            self.focus_page("briefing")
        elif key == "question_mark":
            event.prevent_default()
            self.push_screen(Shortcuts())
        elif key == "o":
            self.forms.get(page, self.action_new_task)()
        elif page == "tasks" and key == "v":
            self.switch_list(page)
        elif page == "tasks" and key in ("p", "s"):
            await self.manage(page, "pin" if key == "p" else "stop")
        elif key in ("x", "delete") and page in ("briefing", "decisions", "tasks") and table.display:
            await self.manage(page, "archive")
        elif key == "r" and page == "archive":
            await self.manage(page, "restore")
        elif key in ("e", "d") and page != "context" and table.display:
            self.inspect_row(page, "learn" if key == "e" else "decide")
        elif page == "context" and key == "v":
            self.toggle_context()
        elif page == "context" and key == "x" and table.row_count:
            key_id = int(table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value)
            row = self.context_rows[key_id]
            try:
                await self.write("context", **dict(row, archived=not row["archived"]))
            except (OSError, ValueError) as exc:
                self.status_message(str(exc))
            self.action_refresh_data()
            self.focus_page(page)
        elif key == "slash":
            if page == "briefing" and not table.display:
                self.action_prompt()
            else:
                self.push_screen(Find(), self.find)
        elif key in ("n", "N") and self.search:
            self.find(self.search, reverse=key == "N")
        elif key == "n":
            self.action_new_task()
        elif key == "escape":
            self.clear_search()
            self.focus_page(page)

    def clear_search(self):
        self.search = ""
        self.query_one("#mode", Static).update("NORMAL")

    def find(self, query, reverse=False):
        if query is None:
            return
        self.clear_search()
        if not query:
            return
        page = self.query_one(TabbedContent).active
        table = self.query_one("#" + PAGES[page][1], DataTable)
        rows = self.cache[page][1]
        for offset in range(1, len(rows) + 1):
            index = (table.cursor_row + (-offset if reverse else offset)) % len(rows)
            item = rows[index]
            extra = self.findings.get(item[0], {}).get("memo", "") if page == "decisions" else ""
            if query.casefold() in (" ".join(map(str, item[1:])) + " " + extra).casefold():
                self.search = query
                self.query_one("#mode", Static).update("/" + query[:15])
                table.focus()
                table.move_cursor(row=index, animate=False)
                return
        self.status_message("No matches")

    def on_tabbed_content_tab_activated(self, event):
        self.clear_search()
        if not isinstance(self.focused, Prompt):
            self.focus_page(event.tabbed_content.active)
        else:
            self.query_one("#mode", Static).update("INSERT")

    def focus_page(self, page):
        table = self.query_one("#" + PAGES[page][1], DataTable)
        self.screen.set_focus(table if table.display and table.row_count else None)

    def action_prompt(self):
        self.clear_search()
        self.briefing = False
        self.refresh_chat()
        self.query_one(TabbedContent).active = "briefing"
        self.call_after_refresh(self.query_one("#prompt").focus)

    def show_role(self):
        agent = self.roles[self.role_id]
        if self.topic:
            _, task = self.subject
            label = f"Ask, or tell #{task['id']}'s agent what to do" if task else "Ask about this item"
            line = Text(label, style="bold cyan")
            self.query_one("#role", Static).update(line)
            return
        line = Text("Ctrl+T  " + backends.label(agent["model"]) + " ▾", "dim")
        self.query_one("#role", Static).update(line)

    @on(Click, "#role")
    def action_model(self):
        if self.screen is not self.board or self.query_one(TabbedContent).active != "briefing":
            return
        agent = self.roles[self.role_id]

        async def apply(model):
            if model is not None:
                try:
                    await self.write("settings", model=model, id=agent["id"])
                except (OSError, ValueError) as exc:
                    self.status_message(str(exc))
                self.action_refresh_data()

        self.push_screen(
            ModelPicker(
                "HQ · Chat model and effort",
                agent["model"],
                self.directory,
            ),
            apply,
        )

    async def submit_prompt(self):
        prompt = self.query_one("#prompt", Prompt)
        question = prompt.text.strip()
        if not question:
            return
        word = question.split()[0]
        if question == "/context":
            prompt.load_text("")
            self.action_goto("context")
            return
        if word in COMMANDS and question == word:
            prompt.load_text("")
            await self.run_command(word)
            return
        if len(question.split()) == 1 and question.startswith("/") and question.count("/") == 1:
            self.status_message(f"Unknown command {question} · type / to see commands")
            return
        prompt.recalled = -1
        if self.topic:
            if await self.thread_action("ask", question):
                prompt.load_text("")
                self.drafts.pop(self.topic, None)
            return
        try:
            await self.write("chat", agent=self.role_id, question=question)
        except (OSError, ValueError, sqlite3.Error) as exc:
            self.status_message(str(exc))
            return
        prompt.load_text("")
        self.briefing = False
        self.refresh_chat()
        self.start_chat_worker()

    def open_notice(self, tid):
        if tid:
            self.push_screen(Detail(tid), self.after_detail)

    def refresh_chat(self):
        if self.screen is not self.board or not self.board.query("#transcript"):
            return
        threaded = bool(self.topic)
        self.query_one("#thread-bar").display = threaded
        self.query_one("#learn-chips").display = threaded
        if threaded:
            self._waiting = []
            self._sync_spinner()
            self.refresh_thread()
            return
        self.query_one("#latest").display = False
        turns = self.rows(*chat.visible(
            "", self.role_id, self.directory,
            "question,answer,status,chosen_model,reported_model,replied,tokens,cost",
        ))
        area = self.query_one("#conversation", VerticalScroll)
        visible = bool(turns) and not self.briefing
        area.display = visible
        attention = self.query_one("#attention", DataTable)
        attention.display = self.query_one("#attention-title").display = (
            bool(attention.row_count) and not visible
        )
        self.query_one("#welcome").set_class(visible or attention.display, "compact")
        self.query_one("#chat-column").set_class(attention.display, "compact")
        feed = self.query_one("#feed", Static)
        self.query_one("#recent").display = feed.display = not visible and bool(feed.renderable)
        agent = "HQ"
        if visible and self.thread != (agent, turns):
            follow = not self.thread or self.thread[0] != agent or area.scroll_y >= area.max_scroll_y
            self._waiting = []
            content = conversation(turns, agent, self._waiting)
            self._paint_waiting()
            self._group = Group(*content)
            self.query_one("#transcript", Static).update(self._group)
            self.thread = (agent, turns)
            self.latest_reply = turns[0]["answer"] if turns else ""
            if follow:
                self.call_after_refresh(area.scroll_end, animate=False)
        elif not visible:
            self._waiting = []
        self._sync_spinner()

    _waiting = ()
    _group = None
    _spin_timer = None
    _frame = 0

    def _paint_waiting(self):
        glyph = SPINNER[self._frame % len(SPINNER)]
        pulse = PULSE[(self._frame // 2) % len(PULSE)]
        for note, status in self._waiting:
            note.plain = ""
            note.spans.clear()
            if status == "queued":
                note.append(glyph + " Queued…", pulse)
            elif status == "running":
                note.append(glyph + " Thinking…", pulse)
                note.append("   Ctrl+X or /stop to stop", "dim")
            else:
                note.append(glyph + " Stopping…", pulse)

    def _sync_spinner(self):
        if self._waiting and self._spin_timer is None:
            self._spin_timer = self.set_interval(0.12, self._tick_spinner)
        elif not self._waiting and self._spin_timer is not None:
            self._spin_timer.stop()
            self._spin_timer = None

    def _tick_spinner(self):
        if not self._waiting or self._group is None or not self.is_running:
            self._sync_spinner()
            return
        self._frame += 1
        self._paint_waiting()
        try:
            self.query_one("#transcript", Static).update(self._group)
        except Exception:
            self._sync_spinner()

    def reading(self, page):
        return page in SPLIT_PAGES and not (page == "tasks" and self.history)

    @on(DataTable.RowHighlighted, "#decision-table")
    @on(DataTable.RowHighlighted, "#task-table")
    @on(DataTable.RowHighlighted, "#archive-table")
    def highlighted(self, event):
        if self.screen_stack and self.screen is self.board:
            page = {"task-table": "tasks", "archive-table": "archive"}.get(event.data_table.id, "decisions")
            self.preview(page)
            self.hints(page)

    def hints(self, page):
        """One dim, clickable hint line under the list: only the keys the selected row accepts."""
        key = self.selected_key(page)
        pairs = []
        if page == "decisions" and key:
            finding = self.findings.get(key)
            decidable = key in self.by_decision or key.isdigit() and int(key) in self.open_questions
            pairs = [("enter", "open"), ("e", "learn")]
            pairs += [("d", "decide")] if decidable else []
            pairs += [("w", "write memo")] if finding and not finding.get("memo") else []
            pairs += [("x", "archive")]
        elif page == "tasks" and self.history:
            pairs = [("enter", "inspect or override"), ("e", "learn"), ("v", "work")]
        elif page == "tasks":
            state = self.task_states.get(key)
            pairs = [("enter", "inspect"), ("e", "learn"), ("p", "add to inbox")] if key else []
            pairs += [("s", "stop")] if state in ("running", "queued") else []
            pairs += [("x", "archive")] if state and state not in ("running", "stopping") else []
            pairs += [("n", "new"), ("v", "history")]
        elif page == "archive" and key:
            pairs = [("r", "restore")] + ([] if key.startswith("t") else [("e", "learn")])
        # Narrow terminals drop the secondary keys first; ? keys still lists everything.
        while pairs and sum(len(n) + len(lbl) + 6 for n, lbl in pairs) > self.size.width - 8:
            secondary = [p for p in pairs if p[0] in ("n", "v", "p", "e", "w")]
            pairs.remove(secondary[-1] if secondary else pairs[-1])
        line = Text()
        for i, (name, label) in enumerate(pairs):
            if i:
                line.append("  ·  ", "dim")
            line.append(Text.from_markup(f"[@click=app.hint('{name}')]{'↵' if name == 'enter' else name}[/]"))
            line.append(" " + label, "dim")
        self.query_one("#hints-" + page, Static).update(line)

    async def action_hint(self, name):
        page = self.query_one(TabbedContent).active
        self.focus_page(page)
        if name == "enter":
            self.inspect_row(page)
        else:
            self.simulate_key(name)

    def preview(self, page):
        pane = self.query_one("#reader-" + page, VerticalScroll)
        key = self.selected_key(page) if self.reading(page) else None
        pane.display = bool(key)
        if not key:
            self.previews.pop(page, None)
            return
        table = self.query_one("#" + PAGES[page][1], Rows)
        table.mark_item(key)
        finding = self.findings.get(key)
        decision = self.by_decision.get(key)
        if key.startswith("t"):
            task = self.archived_tasks.get(int(key[1:]))
        else:
            tid = finding["task_id"] if finding else decision["task_id"] if decision else int(key)
            task = self.by_task.get(tid)
        content = reader.preview(key, task, decision, finding, self.open_questions,
                                 work_model(task) if task else "")
        previous = self.previews.get(page)
        if previous != (key, content):
            self.query_one("#copy-" + page, Static).update(content)
            if not previous or previous[0] != key:
                pane.scroll_home(animate=False, immediate=True)
            self.previews[page] = key, content

    def fill(self, page, headers, rows, empty):
        table = self.query_one("#" + PAGES[page][1], DataTable)
        width = max(36, self.size.width - 8 - 2 * len(headers))
        split = self.reading(page)
        if page in SPLIT_PAGES:
            narrow = self.size.width < 94
            self.query_one("#split-" + page).set_class(narrow, "stacked")
            table.cursor_foreground_priority = "renderable" if split else "css"
            table.show_header = not split
            table.set_class(split, "grouped")
            if split:
                width = self.size.width - 10 if narrow else int((self.size.width - 6) * .4) - 4
                headers = []
        ages = {str(r[0]): self.ages.get(str(r[0]), "") for r in rows} if split else {}
        if self.cache.get(page) == (width, rows, headers, empty, ages):
            return
        self.cache[page] = width, rows, headers, empty, ages
        selected = (
            table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value
            if table.row_count
            else None
        )
        table.clear(columns=True)
        if split:
            table.labels = {}
            table.marked = None
            table.add_column("", key="item", width=max(12, width))
            for i, (key, line, height) in enumerate(reader.lines(rows, max(12, width), ages)):
                table.labels[key] = line
                table.add_row(line, key=key, height=height)
                if key == selected:
                    table.move_cursor(row=i, animate=False)
        for label, fraction in headers:
            table.add_column(label, width=int(width * fraction))
        for i, (key, *cells) in enumerate([] if split else rows):
            table.add_row(
                *(
                    Text(
                        " ".join(str(c).split()),
                        style=COLORS.get(c, ""),
                        no_wrap=True,
                        overflow="ellipsis",
                    )
                    for c in cells
                ),
                key=str(key),
            )
            if str(key) == selected:
                table.move_cursor(row=i)
        message = self.query_one("#empty-" + page, Static)
        message.update(empty)
        message.display = not rows and page != "briefing"
        table.display = bool(rows)
        if page == "briefing":
            self.query_one("#attention-title").display = bool(rows)
            self.query_one("#welcome").set_class(bool(rows), "compact")

    def action_refresh_data(self):
        if not self.screen_stack or self.screen is not self.board or not self.board.query("#stats"):
            return
        tasks = self.rows("""SELECT t.*,a.name,a.model,
                           (SELECT group_concat(d.parent) FROM dependencies d JOIN tasks p ON p.id=d.parent
                            WHERE d.task_id=t.id AND p.status!='done') AS waiting
                           FROM tasks t JOIN agents a ON a.id=t.agent_id
                           WHERE t.deleted=0 ORDER BY t.status='done',t.priority,t.id""")
        decisions = inbox.ledger(self.rows)
        active, dismissed, self.open_questions, self.findings = inbox.items(
            self.rows, tasks=tasks, decisions=decisions
        )
        self.by_task = {t["id"]: t for t in tasks}
        self.by_decision = {str(-d["id"]): d for d in decisions}
        archived_tasks = self.rows("""SELECT t.*,a.name,a.model,NULL AS waiting FROM tasks t
                                      JOIN agents a ON a.id=t.agent_id WHERE t.deleted=1 ORDER BY t.id DESC""")
        self.archived_tasks = {t["id"]: t for t in archived_tasks}
        archive = [(f"t{t['id']}", "work", memory.neutral(t["title"], f"Work #{t['id']}"), t["status"])
                   for t in archived_tasks]
        for group in ("work", "decision", "finding"):
            archive += [(key, group, title, detail) for key, _, title, detail in dismissed
                        if group == ("finding" if isinstance(key, str) else "decision" if key < 0 else "work")]
        active = reader.inbox_rows(active, self.findings)
        pending = sum(not d["answer"] for d in decisions)
        counts = Counter(t["status"] for t in tasks)
        self.ages = {str(t["id"]): reader.ago(t["updated"]) for t in tasks}
        self.ages.update({f"t{t['id']}": reader.ago(t["updated"]) for t in archived_tasks})
        self.ages.update({k: reader.ago(f["created"]) for k, f in self.findings.items()})
        self.ages.update({str(-d["id"]): self.ages.get(str(d["task_id"]), "") for d in decisions})
        heartbeat = self.rows("SELECT value FROM meta WHERE key='heartbeat'")
        online = heartbeat and time.time() - float(heartbeat[0]["value"]) < 8
        worker = "[green]●[/] online" if online else "[bright_yellow]○[/] offline  ·  hq start"
        if self.cloud:
            worker = ("[green]●[/] cloud" if online else "[bright_yellow]○[/] cloud · worker offline")
            if not self.cloud.connected:
                worker = "[bright_yellow]○[/] reconnecting · cached"
        summary = "   ".join(
            f"[@click=app.goto('{page}')]"
            + (f"[{reader.STATUS[state][2]}]{reader.STATUS[state][0]}[/] " if state else "") + f"{n} {label}[/]"
            for n, label, page, state in [
                (len(active), "inbox", "decisions", ""),
                (counts["running"], "running", "tasks", "running"),
                (counts["queued"], "queued", "tasks", "queued"),
                (counts["review"], "review", "tasks", "review"),
                (counts["blocked"], "blocked", "tasks", "blocked"),
            ]
            if n
        )
        status = Text.from_markup(f"{summary}   {worker}   [@click=app.shortcuts][dim]? keys[/][/]")
        self.query_one("#stats", Static).update(status)
        folder = self.directory if self.cloud else self.directory.replace(str(Path.home()), "~", 1)
        room = self.size.width - status.cell_len - 25
        self.query_one("#directory-label", Static).update(
            Text(self.feedback, ACCENT) if self.feedback else
            "" if room < 5 else folder if len(folder) <= room else "…" + folder[1 - room :]
        )
        order = {"running": 0, "stopping": 1, "blocked": 2, "review": 3, "queued": 4, "done": 6}
        tasks = sorted(tasks, key=lambda t: (
            5 if t["status"] == "queued" and t["waiting"] else order.get(t["status"], 6),
            t["priority"], -t["id"] if t["status"] == "done" else t["id"]))
        rows = [
            (t["id"], "waiting" if t["waiting"] and t["status"] == "queued" else t["status"],
             ("! " if t["priority"] == 1 else "") + memory.neutral(t["title"], f"Work #{t['id']}"),
             "Needs #" + t["waiting"].replace(",", ", #") if t["waiting"] and t["status"] == "queued"
             else memory.neutral_lines(t["activity"] if t["status"] in ("running", "stopping") else t["note"]),
             work_model(t))
            for t in tasks
        ]
        columns = [("Type", .16), ("Decision / finding", .49), ("Evidence / next step", .35)]
        self.fill("briefing", columns, active, "")
        self.fill("decisions", columns, active, "Nothing needs you.")
        self.heading("decisions", "Inbox", len(active))
        if self.history:
            self.fill("tasks", [("Source", .17), ("Decision", .4), ("Choice", .43)],
                      [(-d["id"], d["source"], d["question"], d["answer"])
                       for d in sorted(decisions, key=lambda d: -d["id"]) if d["answer"]],
                      "No decisions made yet.")
        else:
            self.fill("tasks", [], rows, "No work yet  ·  n to assign some")
        self.heading("tasks", "Operations", len(rows), ("work", "history"), "history" if self.history else "work")
        self.fill("archive", [], archive, "Archive is empty  ·  x archives an item from Inbox or Operations")
        self.heading("archive", "Archive", len(archive))
        self.task_states = {str(t["id"]): t["status"] for t in tasks}
        for page in SPLIT_PAGES:
            self.preview(page)
            self.hints(page)
        agents = self.rows("SELECT * FROM agents ORDER BY id LIMIT 1")
        self.roles = {a["id"]: a for a in agents}
        if self.role_id not in self.roles:
            self.role_id = agents[0]["id"]
        self.show_role()
        entries = self.rows(
            """SELECT c.*,o.metric,o.progress FROM context c
                                LEFT JOIN objectives o ON o.id=c.objective_id
                                WHERE archived=? ORDER BY category,c.id DESC""",
            (int(self.archived),),
        )
        self.context_rows = {e["id"]: e for e in entries}
        self.fill(
            "context",
            [("Type", 0.18), ("Context", 0.40), ("Involvement", 0.24), ("Source", 0.18)],
            [
                (
                    e["id"],
                    e["category"],
                    f"{e['body']} · {e['progress']} / {e['metric']}"
                    if e["objective_id"]
                    else e["body"],
                    e["involvement"],
                    f"Task #{e['task_id']}" if e["task_id"] else e["source"],
                )
                for e in entries
            ],
            "No archived entries."
            if self.archived
            else "Tell HQ what matters in chat, or press o to add context.",
        )
        self.query_one("#toggle-context", Button).label = "Active" if self.archived else "Archived"
        self.query_one("#context .heading", Static).update(
            "Archived context · x restore · v active" if self.archived else "Context · x archive · v archived"
        )
        self.query_one("#recent", Static).update(
            f"Recent activity   [dim]{counts['done']} completed · {len(decisions) - pending} decisions made · {counts['running']} running[/]"
        )
        events = self.rows("SELECT * FROM events ORDER BY id DESC LIMIT 4")
        self.query_one("#feed", Static).update(
            "\n".join(f"{e['created'][5:16]}   {memory.neutral(e['message'], 'Update · inspect work')}" for e in events)
        )
        self.refresh_chat()

    def form(self, title, fields, save):
        self.push_screen(Form(title, fields, save), lambda _: self.action_refresh_data())

    def action_new_task(self):

        async def save(v):
            await self.write("task", agent=self.role_id, **v)

        goals = [(o["body"], o["objective_id"]) for o in self.rows(
            "SELECT body,objective_id FROM context WHERE archived=0 AND objective_id IS NOT NULL"
        )]
        self.form(
            "Assign task",
            [
                ("title", "Task", "", False),
                ("criteria", "Success criteria / evidence", "", True),
                ("directory", "Working directory", self.directory, False),
                ("priority", "Priority", 2, [(v, k) for k, v in PRIORITY.items()]),
                ("objective", "Objective", 0, [("None", 0)] + goals),
                (
                    "model",
                    "Task model · Ctrl+T to choose, blank for automatic routing",
                    "",
                    False,
                ),
            ],
            save,
        )

    def action_settings(self):
        row = self.roles[self.role_id]

        async def save(v):
            await self.write("settings", id=row["id"], **v)

        self.form(
            "HQ settings",
            [
                ("instructions", "Instructions", row["instructions"], True),
                ("model", "Chat model · Ctrl+T to choose", row["model"], False),
            ],
            save,
        )

    def learning_background(self):
        async def save(values):
            await self.write("context", category="Knowledge", **values)

        self.form("Learning background · manage later through HQ chat", [
            ("body", "What do you know already? What should HQ explain?\nOnly used by Learn.", "", True)
        ], save)

    def edit_context(self, row=None):
        row = row or {}

        async def save(v):
            await self.write("context", id=row.get("id"), version=row.get("version"), **v)
            self.archived = bool(v.get("archived"))

        fields = [
            (
                "category",
                "Type",
                row.get("category", "Instruction"),
                [(c, c) for c in memory.CATEGORIES],
            ),
            ("body", "What should HQ know?", row.get("body", ""), True),
            (
                "involvement",
                "Your involvement",
                row.get("involvement", "Default"),
                [(l, l) for l in memory.LEVELS],
            ),
        ]
        if not row or row.get("objective_id"):
            goal = self.rows("SELECT * FROM objectives WHERE id=?", (row.get("objective_id"),))
            goal = goal[0] if goal else {}
            fields.extend(
                [
                    ("metric", "Target · objectives only", goal.get("metric", ""), False),
                    ("progress", "Progress · objectives only", goal.get("progress", ""), False),
                ]
            )
        if row:
            fields.append(
                ("archived", "Visibility", row["archived"], [("Active", 0), ("Archived", 1)])
            )
            revisions = self.rows(
                "SELECT * FROM revisions WHERE entry=? ORDER BY id DESC", (row["id"],)
            )
            history = "\n\n".join(
                f"{r['created']} UTC · {r['source']}\n{r['snapshot']}" for r in revisions
            )
            fields.append(("history", "History", history, None))
        scope = f"Only task #{row['task_id']}" if row.get("task_id") else "Shared across HQ"
        if row.get("category") == "Knowledge":
            fields = [field for field in fields if field[0] != "involvement"]
            scope = "Learning background · used only by Learn"
        self.form(f"Context · {scope}", fields, save)

    def decision(self, row=None, *, on_saved=None):
        if row:

            async def answer(v):
                if v["answer"] != row["answer"] or not row["answer"]:
                    await self.write("answer", id=row["id"], previous=row["answer"], **v)

            fields = [
                (
                    "answer",
                    memory.decision_question(row)
                    + "\n\n"
                    + (row["options"] if row["origin_kind"] == "Made" else learning.decision_facts(row))
                    + (
                        "\n\nChange the answer to override it. This does not undo completed work."
                        if row["answer"]
                        else "\n\nYour decision"
                    ),
                    row["answer"],
                    True,
                )
            ]
            if row["task_id"]:
                fields.append(
                    ("share", "Save to Context", 0, [("Only this task", 0), ("Share across HQ", 1)])
                )
                if row["kind"] == "Required" and not row["answer"]:
                    fields.append(
                        (
                            "resume",
                            "When all required decisions are answered",
                            1,
                            [("Resume linked task", 1), ("Keep paused", 0)],
                        )
                    )
            origin = row["origin_kind"] or row["kind"]
            kind = row["kind"] if origin == row["kind"] else f"{origin} → {row['kind']}"
            link = f" · Work #{row['task_id']}" if row["task_id"] else ""
            title = f"{kind} · #{row['id']} · {row['source']}{link}"
            if on_saved:
                def back(saved):
                    if saved:
                        on_saved()

                self.push_screen(Form(title, fields, answer), back)
            else:
                self.form(title, fields, answer)
            return

        async def save(v):
            if not v["question"] or not v["options"]:
                raise ValueError("Question and options are required.")
            await self.write("decision", **v)

        choices = [
            (t["title"], t["id"])
            for t in self.rows("SELECT * FROM tasks WHERE deleted=0 AND status IN ('queued','blocked','review')")
        ]
        self.form(
            "New decision",
            [
                ("kind", "Type", "Required", [(k, k) for k in memory.KINDS]),
                ("question", "Question", "", True),
                ("options", "Evidence and tradeoffs", "", True),
                ("answer", "Choice · Made only", "", True),
                ("task", "Linked work · only Required pauses work", 0, [("None", 0)] + choices),
            ],
            save,
        )

    def selected_key(self, page):
        table = self.query_one("#" + PAGES[page][1], DataTable)
        if table.row_count:
            return table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value

    def heading(self, page, title, count, views=(), active=""):
        """`Title  count` on the left; sub-views as dim words on the right, the active one plain."""
        line = Text(title, "bold")
        line.append(f"  {count}", "dim")
        if views:
            right = Text()
            for i, view in enumerate(views):
                right.append("  ·  " if i else "", "dim")
                right.append(view, ACCENT if view == active else "dim")
            gap = max(2, self.size.width - 6 - line.cell_len - right.cell_len)
            line.append(" " * gap)
            line.append(right)
        self.query_one("#head-" + page, Static).update(line)

    async def manage(self, page, action):
        key = self.selected_key(page)
        if not key or (page == "tasks" and self.history):
            return
        try:
            if action == "pin":
                await self.write("inbox", key=key, add=True)
                self.status_message("Added to Inbox.")
            elif action == "stop":
                await self.write("transition", id=int(key), status="stop", note="Paused by operator.")
                self.status_message("Stop requested.")
            elif action == "archive":
                if page == "tasks":
                    await self.write("trash", id=int(key))
                else:
                    await self.write("inbox", key=key, add=False)
                self.status_message("Archived  ·  4 to view, r to restore.")
            elif action == "restore":
                if key.startswith("t"):
                    await self.write("restore", id=int(key[1:]))
                else:
                    await self.write("inbox", key=key, add=True)
                self.status_message("Restored.")
        except (OSError, ValueError, sqlite3.Error) as exc:
            self.status_message(str(exc))
        self.action_refresh_data()
        self.focus_page(page)

    def switch_list(self, page):
        self.history = not self.history
        self.clear_search()
        self.action_refresh_data()
        self.focus_page(page)

    def inspect_row(self, page, action="open"):
        key = self.selected_key(page)
        if not key or key.startswith("t"):
            return
        if page == "context":
            self.edit_context(self.rows("SELECT * FROM context WHERE id=?", (int(key),))[0])
            return
        finding = self.findings.get(key)
        item = finding["task_id"] if finding else int(key)
        if item < 0:
            row = self.rows("SELECT * FROM decisions WHERE id=?", (-item,))[0]
            if action == "decide" or (action == "open" and row["answer"]):
                self.decision(row)
            else:
                self.learn(f"decision:{-item}")
        elif action == "decide":
            if item in self.open_questions:
                self.decision(self.open_questions[item])
            else:
                self.status_message("No open decision on this work.")
        elif action == "learn" or finding:
            self.learn(f"task:{item}", finding)
        else:
            self.open_notice(item)

    def learn(self, topic, finding=None):
        """Open an item's discussion as a thread in the Chat tab."""
        self.keep_draft()
        self.topic, self.topic_finding = topic, finding
        if self.cloud:
            self.cloud.topic = topic
        self.restore_draft()
        self.thread = None
        self.briefing = False
        self.query_one(TabbedContent).active = "briefing"
        self.refresh_chat()
        self.show_role()
        self.screen.set_focus(None)

    async def run_command(self, command):
        if command == "/run":
            self.query_one("#prompt", Prompt).load_text("/run ")
            self.status_message("Add a goal. Allows up to three follow-ups including isolated edits.")
        elif command == "/model":
            self.action_model()
        elif command == "/task":
            self.action_new_task()
        elif command == "/inbox":
            self.action_goto("decisions")
        elif command == "/help":
            self.action_shortcuts()
        elif command == "/usage":
            await self.show_usage()
        else:
            action = {"/clear": "clear", "/stop": "stop_turn", "/retry": "retry"}[command]
            try:
                result = await self.write(action, agent=self.role_id, topic=self.topic)
            except (OSError, ValueError, sqlite3.Error) as exc:
                self.status_message(str(exc))
                return
            self.thread = None
            self.refresh_chat()
            if command == "/retry":
                self.start_chat_worker()
            else:
                self.status_message(result)

    async def show_usage(self):
        self.push_screen(Usage())

    async def action_stop_reply(self):
        await self.run_command("/stop")

    def sent_messages(self):
        """Your own messages in the open thread, newest first, without repeats."""
        sql, args = chat.visible(self.topic, self.role_id, self.directory, "question", limit=50)
        return list(dict.fromkeys(
            r["question"] for r in self.rows(sql, args) if r["question"].strip()
        ))

    def leave_topic(self):
        if not self.topic:
            return
        self.keep_draft()
        self.topic, self.topic_finding = "", None
        if self.cloud:
            self.cloud.topic = ""
        self.restore_draft()
        self.thread = None
        self.refresh_chat()
        self.show_role()

    def keep_draft(self):
        text = self.query_one("#prompt", Prompt).text
        if text:
            self.drafts[self.topic] = text
        else:
            self.drafts.pop(self.topic, None)

    def restore_draft(self):
        self.query_one("#prompt", Prompt).load_text(self.drafts.get(self.topic, ""))

    async def thread_action(self, mode, question=""):
        """Run a Learn action in the open item thread. Returns True when a turn was queued."""
        decision, task = self.subject
        if mode == "ask" and not question:
            self.action_prompt()
            return False
        if mode == "choose":
            if decision:
                self.decision(decision)
            else:
                self.status_message("No open decision on this item.")
            return False
        if mode == "work":
            if task:
                self.push_screen(Detail(task["id"]), self.after_detail)
            return False
        if mode == "background":
            self.learning_background()
            return False
        try:
            await self.write(
                "learn", subject=self.topic, question=question,
                finding=self.topic_finding["id"] if self.topic_finding else None,
            )
        except (ValueError, OSError, sqlite3.Error) as exc:
            self.status_message(str(exc))
            return False
        self.refresh_chat()
        self.call_after_refresh(self.query_one("#conversation").scroll_end, animate=False)
        self.start_chat_worker()
        return True

    def refresh_thread(self):
        try:
            data = study.load(self.rows, self.topic, self.topic_finding)
        except (ValueError, IndexError):
            self.leave_topic()
            self.status_message("That item is no longer available.")
            return
        decision, task, questions, findings, turns = data
        # Data refreshes re-show the inbox table on their own schedule: hide it every time.
        for widget in ("#attention", "#attention-title", "#recent", "#feed"):
            self.query_one(widget).display = False
        self.query_one("#conversation").display = True
        self.query_one("#welcome").set_class(True, "compact")
        self.query_one("#chat-column").set_class(False, "compact")
        connected = not self.cloud or self.cloud.connected
        snapshot = ("topic", self.topic, data, connected)
        if snapshot == self.thread:
            return
        follow = self.thread is not None and self.thread[1] == self.topic and self.thread[2][4] != turns
        area = self.query_one("#conversation", VerticalScroll)
        at_end = area.scroll_y >= area.max_scroll_y
        self.thread = snapshot
        chosen = decision or (questions[0] if questions else None)
        if self.subject != (chosen, task):
            self.subject = chosen, task
            self.show_role()
        self.query_one("#lesson-work").display = bool(task)
        self.query_one("#lesson-choose").display = bool(chosen)
        self.query_one("#lesson-choose", Button).label = (
            "d override" if decision and decision["answer"] else "d decide"
        )
        info = study.scope(task) if connected else "reconnecting · cached"
        self.query_one("#thread-title", Static).update(Text(
            f"LEARN · {study.title(decision, task, self.topic_finding)} · {info}", "bold " + ACCENT
        ))
        earlier, latest = study.discussion(turns)
        self.query_one("#transcript", Static).update(Group(*study.card(decision, task, findings), *earlier))
        reply = self.query_one("#latest", Static)
        reply.display = latest is not None
        if latest is not None:
            reply.update(latest)
        self.latest_reply = turns[0]["answer"] if turns and turns[0]["status"] == "sent" else ""
        # A new answer opens at its beginning, not at the end of a long explanation.
        if follow and at_end and turns and turns[0]["status"] in ("sent", "failed"):
            self.call_after_refresh(
                lambda: area.scroll_to(y=max(0, reply.virtual_region.y - 1), animate=False)
            )

    def after_detail(self, tid):
        self.action_refresh_data()
        if isinstance(tid, tuple):
            if self.screen is self.board:
                self.learn(tid[1])
            else:
                self.call_after_refresh(self.learn, tid[1])
        elif tid and tid < 0:
            self.decision(self.rows("SELECT * FROM decisions WHERE id=?", (-tid,))[0])
        elif tid:
            self.form(
                "Retry task",
                [
                    ("guidance", "Additional guidance (optional)", "", True),
                    (
                        "share",
                        "Save guidance to Context",
                        0,
                        [("Only this task", 0), ("Standing instruction", 1)],
                    ),
                ],
                lambda v: self.write("transition", id=tid, status="queued", note=v["guidance"], share=v["share"]),
            )

    @property
    def forms(self):
        return {
            "tasks": self.action_new_task,
            "context": self.edit_context,
            "decisions": self.decision,
        }

    def toggle_context(self):
        self.archived = not self.archived
        self.action_refresh_data()
        self.focus_page("context")

    async def on_button_pressed(self, event):
        action, page = event.button.id.split("-", 1)
        if action == "leave":
            self.leave_topic()
        elif action == "lesson":
            await self.thread_action(page)
        elif action == "toggle":
            self.toggle_context()
        elif action == "new":
            self.forms[page]()
        else:
            self.inspect_row(page)

    def on_data_table_row_selected(self, event):
        self.inspect_row(self.query_one(TabbedContent).active)
