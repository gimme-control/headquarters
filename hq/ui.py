import os
import shlex
import sqlite3
import subprocess
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import ClassVar

from rich.console import Group
from rich.markdown import Markdown
from rich.text import Text
from textual.app import App
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import (
    Button,
    DataTable,
    Input,
    Label,
    Select,
    Static,
    TabbedContent,
    TabPane,
    TextArea,
)

from . import chat, store
from .cli import ensure_worker
from .worker import evidence, log_path

PRIORITY = {1: "Critical", 2: "High", 3: "Normal"}
COLORS = {
    "Critical": "#ff8585",
    "High": "#f4c477",
    "blocked": "#ff8585",
    "review": "#f4c477",
    "running": "#67d9be",
    "done": "#8294aa",
    "Open": "#f4c477",
}
PAGES = {
    "briefing": ("Chat", "attention"),
    "decisions": ("Decisions", "decision-table"),
    "tasks": ("Bottlenecks", "task-table"),
    "agents": ("Agents", "agent-table"),
    "objectives": ("Objectives", "objective-table"),
}

LOGO = """
[#888888]█                     █[/#888888][#eeeeee]                          ▄[/#eeeeee]
[#888888]█▀▀▀█ █▀▀▀█ ▀▀▀▀█ █▀▀▀█[/#888888][#eeeeee] █▀▀▀█ █   █ ▀▀▀▀█ █▀▀▀█ ▀█▀▀▀ █▀▀▀█ █▀▀▀█ █▀▀▀▀[/#eeeeee]
[#888888]█   █ █▀▀▀▀ █▀▀▀█ █   █[/#888888][#eeeeee] █   █ █   █ █▀▀▀█ █      █    █▀▀▀▀ █     ▀▀▀▀█[/#eeeeee]
[#888888]▀   ▀ ▀▀▀▀▀ ▀▀▀▀▀ ▀▀▀▀▀[/#888888][#eeeeee] ▀▀▀▀█ ▀▀▀▀▀ ▀▀▀▀▀ ▀      ▀▀▀▀ ▀▀▀▀▀ ▀     ▀▀▀▀▀[/#eeeeee]
[#eeeeee]                            ▀[/#eeeeee]""".strip()


def agent_markdown(text):
    document = Markdown(text)
    # Keep individual log lines and delegation receipts on separate rows.
    for block in document.parsed:
        for token in block.children or ():
            if token.type == "softbreak":
                token.type = "hardbreak"
    return document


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


class Shortcuts(ModalScreen):
    BINDINGS: ClassVar = [("escape,q,question_mark", "dismiss", "Back")]

    def compose(self):
        with Vertical(classes="panel"):
            yield Static("Keyboard shortcuts", classes="heading")
            yield Static(
                "h  l          Previous / next view     1–5  Jump to view\n"
                "j  k          Down / up a row or log line\n"
                "gg  G         First / last             Ctrl-D/U  Half page\n"
                "Enter         Open selected row         q  Back / quit\n"
                "/             Find in list              n  N  Next / previous\n"
                "Esc           Clear search / leave prompt / close\n\n"
                "i             Chat with agent           Tab  Cycle agent\n"
                "b             Briefing / chat           m    Inbox\n"
                "Ctrl-Z        Suspend UI                fg   Resume in shell\n"
                "o             Create in current view    a  New agent\n"
                "Ctrl-J/K      Next / previous field     Ctrl-S  Save\n"
                "?             Toggle this help"
            )


class Find(ModalScreen):
    BINDINGS: ClassVar = [("escape", "dismiss", "Cancel")]

    def compose(self):
        with Vertical(classes="panel"):
            yield Input(placeholder="/ Find in current view")

    def on_input_submitted(self, event):
        event.stop()
        self.dismiss(event.value.strip())


class Inbox(ModalScreen):
    BINDINGS: ClassVar = [("escape,q", "dismiss", "Back")]

    def compose(self):
        with Vertical(classes="panel"):
            yield Static("Notifications    ·    Enter to inspect task", classes="heading")
            yield DataTable(id="notifications", cursor_type="row", show_header=False)

    def on_mount(self):
        table = self.query_one(DataTable)
        table.add_column("Updates", width=min(66, self.size.width - 12))
        self.items = store.rows("SELECT * FROM notices ORDER BY id DESC LIMIT 100")
        for row in self.items:
            table.add_row(Text(f"{row['created'][5:16]}  {row['message']}"))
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


class Prompt(Input):
    BINDINGS: ClassVar = [
        Binding("tab", "cycle", "Next agent", priority=True),
        ("escape", "leave", "Back"),
    ]

    def action_cycle(self):
        self.app.cycle_role()

    def on_focus(self):
        self.screen.query_one("#mode", Static).update("INSERT")

    def on_blur(self):
        self.screen.query_one("#mode", Static).update("NORMAL")

    def action_leave(self):
        self.app.focus_page("briefing")


class Form(ModalScreen):
    BINDINGS: ClassVar = [
        ("escape", "dismiss", "Cancel"),
        ("ctrl+s", "save", "Save"),
        Binding("ctrl+j", "focus_next", "Next field", priority=True),
        Binding("ctrl+k", "focus_previous", "Previous field", priority=True),
    ]

    def action_focus_next(self):
        self.focus_next()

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
                    if isinstance(kind, list):
                        yield Select(kind, value=value, allow_blank=False, id=key)
                    elif kind:
                        yield TextArea(value, id=key, tab_behavior="focus")
                    else:
                        yield Input(value, id=key)
            yield Static("", id="error", markup=False)
            with Horizontal():
                yield Button("Save  ^S", id="save", variant="primary")
                yield Button("Cancel  Esc", id="cancel")

    def on_button_pressed(self, event):
        event.stop()
        if event.button.id == "save":
            self.action_save()
        else:
            self.dismiss()

    def action_save(self):
        values = {}
        for key, _, _, _ in self.fields:
            widget = self.query_one(f"#{key}")
            value = widget.text if isinstance(widget, TextArea) else widget.value
            values[key] = value.strip() if isinstance(value, str) else value
        try:
            self.save(values)
        except (ValueError, sqlite3.Error, OSError) as exc:
            self.query_one("#error", Static).update(str(exc))
            return
        self.dismiss()


class Detail(ModalScreen):
    BINDINGS: ClassVar = [("escape,q", "dismiss", "Back")]
    previous = ""
    output = None

    def on_key(self, event):
        log = self.query_one("#log", VerticalScroll)
        y = motion(event.key, self.previous, log.scroll_y, log.content_size.height, log.max_scroll_y)
        self.previous = event.key
        if y is not None:
            event.stop()
            event.prevent_default()
            log.scroll_to(y=y, animate=False, immediate=True)

    def __init__(self, tid):
        super().__init__()
        self.tid = tid

    def compose(self):
        with Vertical(classes="panel", id="detail"):
            yield Static(id="summary", markup=False)
            with VerticalScroll(id="log"):
                yield Static(id="evidence", markup=False)
            with Horizontal():
                for key, label in [
                    ("accept", "Accept"),
                    ("stop", "Stop"),
                    ("retry", "Guide / retry"),
                    ("open", "OpenCode"),
                    ("editor", "Editor"),
                    ("close", "Back q"),
                ]:
                    yield Button(label, id=key, variant="primary" if key == "accept" else "default")

    def on_mount(self):
        self.reload_task()
        self.set_interval(2, self.reload_task)

    def reload_task(self):
        t = store.rows("SELECT * FROM tasks WHERE id=?", (self.tid,))[0]
        self.record = t
        state = t["status"]
        summary = Text(t["title"], style="bold #eeeeee")
        summary.append(f"   {state}\n", COLORS.get(state, "#aaaaaa"))
        summary.append(f"{t['directory']}   ·   #{self.tid}\n\n", "#999999")
        summary.append(t["criteria"], "#dddddd")
        if t["note"]:
            summary.append("\n" + t["note"], "#d8b58b")
        self.query_one("#summary", Static).update(summary)
        self.query_one("#summary").tooltip = str(log_path(self.tid))
        area = self.query_one("#log", VerticalScroll)
        output = evidence(self.tid)
        if self.output != output:
            self.output = output
            follow = area.scroll_y >= area.max_scroll_y
            self.query_one("#evidence", Static).update(agent_markdown(output))
            if follow:
                self.call_after_refresh(area.scroll_end, animate=False)
        self.query_one("#accept").display = state == "review"
        self.query_one("#stop").display = state in ("queued", "running")
        self.query_one("#retry").display = state in ("review", "blocked", "done")
        self.query_one("#open").display = bool(t["session"]) and state not in (
            "running",
            "stopping",
            "queued",
        )

    def on_button_pressed(self, event):
        event.stop()
        action = event.button.id
        t = self.record
        try:
            if action == "retry":
                self.dismiss(self.tid)
                return
            if action in ("editor", "open"):
                cmd = (
                    shlex.split(os.environ.get("EDITOR") or "nvim") + [t["directory"]]
                    if action == "editor"
                    else [os.environ.get("HQ_OPENCODE", "opencode"), "--session", t["session"]]
                )
                with self.app.suspend():
                    subprocess.run(cmd, cwd=t["directory"], check=True)
                return
            if action == "accept":
                store.transition(self.tid, "done", "Evidence accepted.")
            elif action == "stop":
                store.transition(self.tid, "stop", "Paused by operator.")
            self.dismiss()
        except (ValueError, OSError, subprocess.CalledProcessError) as exc:
            self.notify(str(exc), severity="error")


class HQ(App):
    TITLE = "Headquarters"
    CSS_PATH = "ui.tcss"
    BINDINGS: ClassVar = [
        ("i", "prompt", "Compose"),
        ("a", "new_agent", "New agent"),
        ("q", "quit", "Quit"),
        Binding("ctrl+z", "suspend_process", "Suspend", priority=True),
    ]
    previous = ""
    search = ""

    def compose(self):
        with TabbedContent():
            for i, (page, (title, table)) in enumerate(PAGES.items(), 1):
                with TabPane(f"{i} {title}", id=page):
                    if page == "briefing":
                        with VerticalScroll(id="conversation"):
                            yield Static(id="transcript", markup=False)
                        with Vertical(id="welcome"):
                            yield Static(LOGO, id="logo")
                            with Vertical(id="composer"):
                                yield Prompt(placeholder="Ask a question or delegate work…", id="prompt")
                                yield Static(id="role")
                            yield Static(id="hints")
                        yield Static("Needs attention  [#888888]↵ inspect[/]", id="attention-title")
                    else:
                        yield Static(title, classes="heading")
                    yield DataTable(id=table, cursor_type="row", show_header=page != "briefing")
                    yield Static(id=f"empty-{page}", classes="empty")
                    if page == "briefing":
                        yield Static("Recent activity", id="recent")
                        yield Static(id="feed", markup=False)
                    else:
                        with Horizontal():
                            yield Button(
                                {
                                    "tasks": "New task",
                                    "agents": "New agent",
                                    "decisions": "New decision",
                                    "objectives": "New objective",
                                }[page],
                                id=f"new-{page}",
                                variant="primary",
                            )
                            yield Button(
                                {"tasks": "Inspect", "decisions": "Answer"}.get(page, "Edit") + "  ↵",
                                id=f"edit-{page}",
                            )
                            if page == "agents":
                                yield Button("Running task", id="work-agents")
        with Horizontal(id="statusline"):
            yield Static("NORMAL", id="mode", markup=False)
            yield Static(id="directory-label", markup=False)
            yield Static(id="stats")

    def on_mount(self):
        self.cache = {}
        self.role_id = None
        self.thread = None
        self.briefing = False
        self.last_notice = int(
            (store.rows("SELECT value FROM meta WHERE key='seen'") or [{"value": 0}])[0]["value"]
        )
        self.board = self.screen
        self.action_refresh_data()
        self.focus_page("briefing")
        self.set_interval(2, lambda: self.is_running and self.action_refresh_data())
        self.set_interval(0.5, lambda: self.is_running and self.refresh_chat())

    def on_key(self, event):
        if self.screen is not self.board or isinstance(self.focused, Input):
            return
        key = event.key
        tabs = self.query_one(TabbedContent)
        page = tabs.active
        table = self.query_one("#" + PAGES[page][1], DataTable)
        previous = self.previous
        self.previous = key
        row = motion(key, previous, table.cursor_row, table.size.height, table.row_count - 1)
        conversation = self.query_one("#conversation")
        if page == "briefing" and conversation.display:
            y = motion(
                key, previous, conversation.scroll_y, conversation.size.height, conversation.max_scroll_y
            )
            if y is not None:
                conversation.scroll_to(y=y, animate=False, immediate=True)
                return
        if key in ("1", "2", "3", "4", "5"):
            tabs.active = list(PAGES)[int(key) - 1]
        elif key in ("h", "l"):
            pages = list(PAGES)
            tabs.active = pages[(pages.index(page) + (1 if key == "l" else -1)) % len(pages)]
        elif row is not None and table.row_count:
            table.focus()
            table.move_cursor(row=row, animate=False)
        elif key == "m":
            self.push_screen(Inbox(), self.open_notice)
        elif key == "b":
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
            if query.casefold() in " ".join(map(str, rows[index][1:])).casefold():
                self.search = query
                self.query_one("#mode", Static).update("/" + query[:15])
                table.focus()
                table.move_cursor(row=index, animate=False)
                return
        self.notify("No matches", timeout=2)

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

    def cycle_role(self):
        keys = list(self.roles)
        self.role_id = keys[(keys.index(self.role_id) + 1) % len(keys)]
        self.show_role()
        self.briefing = False
        self.refresh_chat()

    def show_role(self):
        agent = self.roles[self.role_id]
        line = Text(agent["name"], style="bold #e5ae74")
        line.append("   " + (agent["model"] or "OpenCode default"), "#999999")
        self.query_one("#role", Static).update(line)

    def on_input_submitted(self, event):
        if event.input.id == "prompt":
            question = event.value.strip()
            if not question:
                return
            chat.send(self.role_id, os.getcwd(), question)
            event.input.value = ""
            self.briefing = False
            self.refresh_chat()
            try:
                if ensure_worker():
                    self.notify("Started worker for chat and queued tasks.")
            except OSError as exc:
                self.notify(f"Message queued. Start worker: {exc}", severity="error")

    def open_notice(self, tid):
        if tid:
            self.push_screen(Detail(tid), self.after_detail)

    def refresh_chat(self):
        if self.screen is not self.board or not self.board.query("#transcript"):
            return
        turns = store.rows(
            """SELECT question,answer,status FROM turns WHERE directory=? AND agent_id=?
                              ORDER BY id DESC LIMIT 100""",
            (os.getcwd(), self.role_id),
        )
        area = self.query_one("#conversation", VerticalScroll)
        visible = bool(turns) and not self.briefing
        area.display = visible
        attention = self.query_one("#attention", DataTable)
        attention.display = self.query_one("#attention-title").display = (
            bool(attention.row_count) and not visible
        )
        self.query_one("#welcome").set_class(visible or attention.display, "compact")
        feed = self.query_one("#feed", Static)
        self.query_one("#recent").display = feed.display = not visible and bool(feed.renderable)
        agent = self.roles[self.role_id]["name"]
        if visible and self.thread != (agent, turns):
            follow = not self.thread or self.thread[0] != agent or area.scroll_y >= area.max_scroll_y
            content = []
            for turn in reversed(turns):
                content.append(Text("You", "bold #aaaaaa"))
                content.append(Text(turn["question"] + "\n"))
                content.append(Text(agent, "bold #e5ae74"))
                if turn["status"] == "failed":
                    content.append(Text(turn["answer"], "#ff8585"))
                elif turn["answer"]:
                    content.append(agent_markdown(turn["answer"]))
                if turn["status"] in ("queued", "running"):
                    content.append(Text("Queued…" if turn["status"] == "queued" else "Thinking…", "dim"))
                content.append(Text(""))
            self.query_one("#transcript", Static).update(Group(*content))
            self.thread = (agent, turns)
            if follow:
                self.call_after_refresh(area.scroll_end, animate=False)

    def notify_updates(self):
        updates = store.rows("SELECT * FROM notices WHERE id>? ORDER BY id", (self.last_notice,))
        if not updates:
            return
        self.last_notice = updates[-1]["id"]
        store.execute("INSERT OR REPLACE INTO meta VALUES ('seen',?)", (str(self.last_notice),))
        message = (
            updates[-1]["message"]
            if len(updates) == 1
            else f"{len(updates)} updates · {updates[-1]['message']}"
        )
        self.notify(message, title="Headquarters  ·  m inbox")
        if any(row["task_id"] for row in updates):
            self.bell()

    def fill(self, page, headers, rows, empty):
        table = self.query_one("#" + PAGES[page][1], DataTable)
        width = max(48, min(self.size.width - 6, 104) - 2 - 2 * len(headers))
        if self.cache.get(page) == (width, rows):
            return
        self.cache[page] = width, rows
        selected = (
            table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value
            if table.row_count
            else None
        )
        table.clear(columns=True)
        for label, fraction in headers:
            table.add_column(label, width=int(width * fraction))
        for i, (key, *cells) in enumerate(rows):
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
        if self.screen is not self.board or not self.board.query("#stats"):
            return
        tasks = store.rows("""SELECT t.*,a.name FROM tasks t JOIN agents a ON a.id=t.agent_id
                           ORDER BY t.status='done',t.priority,t.id""")
        decisions = store.rows("SELECT * FROM decisions ORDER BY answer!='',id DESC")
        counts = Counter(t["status"] for t in tasks)
        pending = sum(not d["answer"] for d in decisions)
        heartbeat = store.rows("SELECT value FROM meta WHERE key='heartbeat'")
        online = heartbeat and time.time() - float(heartbeat[0]["value"]) < 8
        worker = "[#9acb91]●[/] online" if online else "[#d8af81]○[/] offline  ·  hq start"
        summary = "   ".join(
            f"{n} {label}"
            for n, label in [
                (pending, "decisions"),
                (counts["running"], "running"),
                (counts["queued"], "queued"),
                (counts["review"], "review"),
                (counts["blocked"], "blocked"),
            ]
            if n
        )
        status = Text.from_markup(f"{summary}   {worker}")
        self.query_one("#stats", Static).update(status)
        folder = str(Path.cwd()).replace(str(Path.home()), "~", 1)
        room = self.size.width - status.cell_len - 25
        self.query_one("#directory-label", Static).update(
            "" if room < 5 else folder if len(folder) <= room else "…" + folder[1 - room :]
        )
        self.query_one("#hints", Static).update(
            "[#dddddd]i[/] chat   [#dddddd]tab[/] agent   [#dddddd]enter[/] send   [#dddddd]b[/] briefing   [#dddddd]m[/] inbox   [#dddddd]?[/] keys"
        )
        headers = [("Priority", 0.15), ("Task", 0.43), ("Agent", 0.24), ("State", 0.18)]
        rows = [(t["id"], PRIORITY[t["priority"]], t["title"], t["name"], t["status"]) for t in tasks]
        self.fill(
            "briefing",
            headers,
            [r for r in rows if r[-1] in ("blocked", "review")],
            "",
        )
        self.fill("tasks", headers, rows, "No tasks yet.  Press N to assign one.")
        self.fill(
            "decisions",
            [("Status", 0.18), ("Question", 0.44), ("Options / answer", 0.38)],
            [
                (
                    d["id"],
                    "Answered" if d["answer"] else "Open",
                    d["question"],
                    d["answer"] or d["options"],
                )
                for d in decisions
            ],
            "No decisions yet.  Add a question and compare options.",
        )
        agents = store.rows("SELECT * FROM agents ORDER BY id")
        self.roles = {a["id"]: a for a in agents}
        if self.role_id not in self.roles:
            self.role_id = agents[0]["id"]
        self.show_role()
        self.running = {t["id"]: t for t in tasks if t["status"] == "running"}
        by_agent = defaultdict(list)
        for t in self.running.values():
            by_agent[t["agent_id"]].append(t["title"])
        self.query_one("#work-agents").display = bool(self.running)
        self.fill(
            "agents",
            [("Role", 0.29), ("Active", 0.12), ("Model", 0.24), ("Work / role", 0.35)],
            [
                (
                    a["id"],
                    a["name"],
                    len(by_agent[a["id"]]),
                    a["model"] or "Default",
                    ", ".join(by_agent[a["id"]]) or a["instructions"],
                )
                for a in agents
            ],
            "Press A to add a role.",
        )
        self.fill(
            "objectives",
            [("Outcome", 0.36), ("Target", 0.32), ("Progress", 0.32)],
            [
                (o["id"], o["title"], o["metric"], o["progress"])
                for o in store.rows("SELECT * FROM objectives")
            ],
            "Add an outcome and a measurable target.",
        )
        events = store.rows("SELECT * FROM events ORDER BY id DESC LIMIT 4")
        self.query_one("#feed", Static).update(
            "\n".join(f"{e['created'][5:16]}   {e['message']}" for e in events)
        )
        self.refresh_chat()
        self.notify_updates()

    def form(self, title, fields, save):
        self.push_screen(Form(title, fields, save), lambda _: self.action_refresh_data())

    def action_new_task(self):

        def save(v):
            if not v["title"] or not v["criteria"]:
                raise ValueError("Add a task and describe what counts as success.")
            directory = Path(v["directory"]).expanduser().resolve()
            if not v["directory"] or not directory.is_dir():
                raise ValueError("Choose an existing directory.")
            store.execute(
                """INSERT INTO tasks(title,agent_id,directory,criteria,priority,objective_id)
                          VALUES (?,?,?,?,?,?)""",
                (
                    v["title"],
                    v["agent"],
                    str(directory),
                    v["criteria"],
                    v["priority"],
                    v["objective"] or None,
                ),
            )
            store.event("Queued: " + v["title"])

        agents = [(a["name"], a["id"]) for a in store.rows("SELECT * FROM agents")]
        goals = [(o["title"], o["id"]) for o in store.rows("SELECT * FROM objectives")]
        self.form(
            "Assign task",
            [
                ("title", "Task", "", False),
                ("agent", "Agent", self.role_id, agents),
                ("criteria", "Success criteria / evidence", "", True),
                ("directory", "Working directory", os.getcwd(), False),
                ("priority", "Priority", 2, [(v, k) for k, v in PRIORITY.items()]),
                ("objective", "Objective", 0, [("None", 0)] + goals),
            ],
            save,
        )

    def action_new_agent(self, row=None):
        row = row or {}

        def save(v):
            if not v["name"] or not v["instructions"]:
                raise ValueError("Name and instructions are required.")
            store.execute(
                """INSERT INTO agents(id,name,instructions,model) VALUES (?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET name=excluded.name,instructions=excluded.instructions,model=excluded.model""",
                (row.get("id"), v["name"], v["instructions"], v["model"]),
            )

        self.form(
            "Agent",
            [
                ("name", "Role", row.get("name", ""), False),
                ("instructions", "Instructions", row.get("instructions", ""), True),
                ("model", "Model · provider/model or blank for default", row.get("model", ""), False),
            ],
            save,
        )

    def objective(self, row=None):
        row = row or {}

        def save(v):
            if not v["title"] or not v["metric"]:
                raise ValueError("Outcome and target are required.")
            store.execute(
                """INSERT INTO objectives(id,title,metric,progress) VALUES (?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET title=excluded.title,metric=excluded.metric,progress=excluded.progress""",
                (row.get("id"), v["title"], v["metric"], v["progress"] or "Not measured"),
            )

        self.form(
            "Objective",
            [
                (k, label, row.get(k, ""), True)
                for k, label in [
                    ("title", "Outcome"),
                    ("metric", "Target"),
                    ("progress", "Current measurement"),
                ]
            ],
            save,
        )

    def decision(self, row=None):
        if row:

            def answer(v):
                if not v["answer"]:
                    raise ValueError("Enter your decision.")
                store.execute("UPDATE decisions SET answer=? WHERE id=?", (v["answer"], row["id"]))
                store.event("Answered: " + row["question"])
                if row["task_id"]:
                    self.notify("Use Guide / retry on the linked task to resume.")

            self.form(
                "Decision",
                [("answer", row["question"] + "\n\n" + row["options"], row["answer"], True)],
                answer,
            )
            return

        def save(v):
            if not v["question"] or not v["options"]:
                raise ValueError("Question and options are required.")
            store.request_decision(v["question"], v["options"], v["task"] or None)

        choices = [
            (t["title"], t["id"])
            for t in store.rows("SELECT * FROM tasks WHERE status IN ('queued','blocked','review')")
        ]
        self.form(
            "New decision",
            [
                ("question", "Question", "", True),
                ("options", "Options and tradeoffs", "", True),
                ("task", "Hold task until answered", 0, [("None", 0)] + choices),
            ],
            save,
        )

    def inspect_row(self, page):
        table = self.query_one("#" + PAGES[page][1], DataTable)
        if not table.row_count:
            return
        key = int(table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value)
        if page in ("briefing", "tasks"):
            self.push_screen(Detail(key), self.after_detail)
        else:
            row = store.rows(f"SELECT * FROM {page} WHERE id=?", (key,))[0]
            self.forms[page](row)

    def after_detail(self, tid):
        self.action_refresh_data()
        if tid:
            self.form(
                "Retry task",
                [("guidance", "Additional guidance (optional)", "", True)],
                lambda v: store.transition(tid, "queued", v["guidance"]),
            )

    @property
    def forms(self):
        return {
            "agents": self.action_new_agent,
            "tasks": self.action_new_task,
            "objectives": self.objective,
            "decisions": self.decision,
        }

    def on_button_pressed(self, event):
        action, page = event.button.id.split("-", 1)
        if action == "work":
            table = self.query_one("#agent-table", DataTable)
            agent = int(table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value)
            jobs = [(t["title"], tid) for tid, t in self.running.items() if t["agent_id"] == agent]
            if not jobs:
                self.notify("This agent is idle.")
            elif len(jobs) == 1:
                self.push_screen(Detail(jobs[0][1]), self.after_detail)
            else:
                self.form(
                    "Running tasks",
                    [("job", "Task", jobs[0][1], jobs)],
                    lambda v: self.call_later(self.push_screen, Detail(v["job"]), self.after_detail),
                )
        elif action == "new":
            self.forms[page]()
        else:
            self.inspect_row(page)

    def on_data_table_row_selected(self, event):
        self.inspect_row(self.query_one(TabbedContent).active)
