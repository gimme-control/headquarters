"""An independent reading and discussion space shared by Attention and Operations."""

import sqlite3
from typing import ClassVar

from rich.console import Group
from rich.markdown import Markdown
from rich.text import Text
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Static, TextArea

from . import learning, memory


class Question(TextArea):
    BINDINGS: ClassVar = [
        Binding("enter", "send", "Send", priority=True),
        Binding("ctrl+j,shift+enter", "newline", "New line", priority=True),
        Binding("escape", "read", "Back to reading", priority=True),
    ]

    async def action_send(self):
        await self.screen.ask(self.screen.mode, self.text.strip())

    def action_newline(self):
        self.replace("\n", *sorted(self.selection), maintain_selection_offset=False)

    def action_read(self):
        self.screen.reading()


class Study(ModalScreen):
    def __init__(self, topic, finding=None):
        super().__init__()
        self.topic = topic
        self.finding = finding
        self.mode = "ask"
        self.previous = None
        self.turns = None
        self.decision = None
        self.work = None

    def compose(self):
        with Vertical(id="study", classes="panel"):
            yield Static(id="study-title", markup=False)
            with VerticalScroll(id="reading"):
                yield Static(id="lesson", markup=False)
                yield Static(id="latest", markup=False)
            yield Static(id="learn-error", markup=False)
            with Horizontal(id="depths"):
                for key, mode in zip("123t", ("brief", "understand", "deep", "compare")):
                    yield Button(f"{key} {learning.LESSONS[mode][0]}", id=mode)
            yield Static(id="ask-label", markup=False)
            yield Question(id="ask-text", tab_behavior="focus")
            with Horizontal(id="learn-actions"):
                yield Button("i Ask", id="ask", variant="primary")
                yield Button("p My take", id="challenge")
                yield Button("d Decide", id="choose")
                yield Button("w Work", id="work")
                yield Button("q Back", id="back")

    def on_mount(self):
        if self.app.cloud:
            self.app.cloud.topic = self.topic
        self.query_one("#learn-error").display = False
        if self.topic in self.app.drafts:
            mode, text = self.app.drafts[self.topic]
            self.mode = mode
            self.query_one("#ask-text", Question).load_text(text)
        self.reload()
        self.reading()
        self.set_interval(0.5, self.reload)

    def on_unmount(self):
        if self.app.cloud and self.app.cloud.topic == self.topic:
            self.app.cloud.topic = ""

    def on_text_area_changed(self, event):
        if event.text_area.text:
            self.app.drafts[self.topic] = self.mode, event.text_area.text
        else:
            self.app.drafts.pop(self.topic, None)

    def error(self, message):
        error = self.query_one("#learn-error", Static)
        error.update(message)
        error.display = bool(message)

    def reading(self):
        self.query_one("#ask-text").display = False
        self.query_one("#depths").display = True
        self.query_one("#ask-label", Static).update(
            "p  Test your thinking   ·   b  Learning background"
        )
        self.query_one("#reading").focus()

    def compose_question(self, mode):
        self.mode = mode
        self.query_one("#depths").display = False
        self.error("")
        label = "Ask about this item" if mode == "ask" else "Challenge my view · no action"
        self.query_one("#ask-label", Static).update(label + "   Enter send · Esc read")
        field = self.query_one("#ask-text", Question)
        field.display = True
        field.focus()

    def reload(self):
        if self.app.screen is not self:
            return
        decision, task = learning.subject(self.app.rows, self.topic)
        questions, findings = learning.related(self.app.rows, task["id"]) if task else ([], [])
        if self.finding:
            findings = [self.finding, *(r for r in findings if r["id"] != self.finding["id"])]
        turns = self.app.rows(
            "SELECT mode,question,answer,status FROM turns WHERE topic=? ORDER BY id DESC LIMIT 50",
            (self.topic,),
        )
        connected = not self.app.cloud or self.app.cloud.connected
        snapshot = decision, task, questions, findings, turns, connected
        if snapshot == self.previous:
            return
        area = self.query_one("#reading", VerticalScroll)
        self.decision, self.work = decision or (questions[0] if questions else None), task
        self.previous = snapshot
        self.query_one("#work").display = bool(task)
        self.query_one("#choose").display = bool(self.decision)
        self.query_one("#choose", Button).label = (
            "d Override" if decision and decision["answer"] else "d Decide"
        )
        title = (
            f"{decision['kind']} #{decision['id']}"
            if decision
            else f"Work #{task['id']} · {task['status']}"
        )
        if self.finding:
            title = f"Finding #{self.finding['id']} · work #{task['id']}"
        info = "Discussion only" if connected else "Reconnecting · cached"
        self.query_one("#study-title", Static).update(
            Text(f"LEARN   /   {title}   ·   {info}", "bold #e5ae74")
        )
        content = []
        if self.decision:
            row = self.decision
            content.append(Text(memory.decision_question(row), "bold #ffffff"))
            facts = learning.decision_facts(row)
            if facts:
                content.append(Text(f"Evidence · {row['source']}\n", "#8dcaba") + Text(facts))
            if row["answer"]:
                content.append(Text(f"Recorded choice · {row['answer']}", "#b6b6b6"))
            else:
                paused = task and row["kind"] == "Required"
                state = "Work paused" if paused else "Nonblocking"
                content.append(Text(f"{state} · Only Decide saves an answer.", "#bbbbbb"))
        if task:
            content.append(
                Text(
                    f"Work #{task['id']} · {memory.neutral(task['title'], 'Linked task')}",
                    "bold #8dcaba",
                )
            )
            content.append(Text(memory.neutral_lines(task["criteria"])))
            if task["note"] and task["note"] != "Awaiting decision":
                content.append(Text(memory.neutral_lines(task["note"]), "#bbbbbb"))
            for finding in findings[:3]:
                content.append(
                    Text(
                        f"Finding #{finding['id']} · {memory.neutral(finding['message'])}",
                        "#b9d5cd",
                    )
                )
        if not turns:
            content.append(Text("\nChoose a depth or ask your own question.", "#999999"))
        latest = self.query_one("#latest", Static)
        latest.display = bool(turns)
        for index in range(len(turns) - 1, -1, -1):
            turn = turns[index]
            label = learning.LESSONS[turn["mode"]][0]
            content.append(Text("\n" + label, "bold #e5ae74"))
            if turn["question"]:
                content.append(Text(turn["question"] + "\n"))
            if turn["status"] == "sent":
                reply = Markdown(turn["answer"])
            elif turn["status"] == "failed":
                reply = Text(turn["answer"], "#ff8585")
            else:
                reply = Text(
                    "Queued…" if turn["status"] == "queued" else "Reading the evidence…", "dim"
                )
            if index:
                content.append(reply)
            else:
                latest.update(reply)
        # A new answer opens at its beginning, not at the end of a long explanation.
        follow = (
            self.turns is not None and turns != self.turns and area.scroll_y >= area.max_scroll_y
        )
        self.turns = turns
        self.query_one("#lesson", Static).update(Group(*content))
        if follow and turns and turns[0]["status"] in ("sent", "failed"):
            self.call_after_refresh(self.show_reply)

    def show_reply(self):
        area = self.query_one("#reading", VerticalScroll)
        latest = self.query_one("#latest", Static)
        area.scroll_to(y=max(0, latest.virtual_region.y - 1), animate=False)

    async def ask(self, mode, question=""):
        self.error("")
        try:
            await self.app.write(
                "learn",
                subject=self.topic,
                mode=mode,
                question=question,
                finding=self.finding["id"] if self.finding else None,
            )
        except (ValueError, OSError, sqlite3.Error) as exc:
            self.error(str(exc))
            return
        if question:
            self.query_one("#ask-text", Question).load_text("")
        self.reading()
        self.reload()
        self.call_after_refresh(self.query_one("#reading").scroll_end, animate=False)
        self.app.start_chat_worker(self.error)

    async def handle(self, action):
        if action == "back":
            self.dismiss()
        elif action in ("ask", "challenge"):
            self.compose_question(action)
        elif action in learning.LESSONS:
            await self.ask(action)
        elif action == "choose" and self.decision:
            self.app.decision(self.decision, on_saved=self.dismiss)
        elif action == "work" and self.work:
            self.app.inspect_evidence(self)
        elif action == "background":
            self.app.learning_background()

    async def on_button_pressed(self, event):
        event.stop()
        await self.handle(event.button.id)

    async def on_key(self, event):
        if isinstance(self.focused, Question):
            return
        key = event.key
        action = {
            "1": "brief",
            "2": "understand",
            "3": "deep",
            "t": "compare",
            "i": "ask",
            "p": "challenge",
            "b": "background",
            "w": "work",
            "d": "choose",
            "q": "back",
            "escape": "back",
        }.get(key)
        area = self.query_one("#reading", VerticalScroll)
        if action:
            event.stop()
            event.prevent_default()
            await self.handle(action)
        elif key in ("j", "k", "ctrl+d", "ctrl+u"):
            delta = 1 if key in ("j", "k") else max(1, area.size.height // 2)
            area.scroll_relative(y=delta if key in ("j", "ctrl+d") else -delta, animate=False)
        elif key in ("g", "G"):
            (area.scroll_home if key == "g" else area.scroll_end)(animate=False)
