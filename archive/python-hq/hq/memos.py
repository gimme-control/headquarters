"""Worker reports: one memo per run, stored and shown exactly as the agent wrote it.

A report is plain text between two marker lines:

    HQ_REPORT done
    Subject: One line saying what happened
    The body, in the agent's own words.
    HQ_END

The status word is the only part HQ interprets. Nothing else is edited or filtered.
"""

START = "HQ_REPORT"
END = "HQ_END"
STATUSES = ("done", "blocked", "needs-you")

# How a memo should read. Not enforced: HQ stores and shows whatever the agent writes.
STYLE = """Write it like a short email to a busy reader:
- Subject: a headline of 80 characters or less that says what happened.
- Body: about 3-6 sentences. Say what happened, the key evidence (files, commands, test
  results), and what you need from the user, if anything. Be concise and to the point."""

INSTRUCTIONS = f"""When you finish, write one report to the user at the very end. It appears in their
Inbox as a memo from you, exactly as written. Put it between these marker lines:
HQ_REPORT done
Subject: One headline of 80 characters or less
About 3-6 sentences: what happened, the key evidence, and what you need from the user.
HQ_END
{STYLE}
The word after HQ_REPORT is the status:
- done: finished, with evidence for each acceptance criterion
- blocked: could not finish; say why and what would unblock it
- needs-you: you stopped because the user must decide something; lay out the options,
  what each costs, and which you would pick and why. Then stop working.
Write exactly one report, as your last output."""


def is_marker(line):
    line = line.strip()
    return line == END or line == START or line.startswith(START + " ")


class Collector:
    """Gathers complete report blocks from streamed text, across chunk boundaries."""

    def __init__(self):
        self.lines = None

    def feed(self, text):
        done = []
        for raw in text.splitlines():
            line = raw.strip()
            if line == START or line.startswith(START + " "):
                if self.lines is not None:
                    done.append("\n".join(self.lines))
                self.lines = [line]
            elif self.lines is None:
                continue
            elif line == END:
                done.append("\n".join(self.lines))
                self.lines = None
            else:
                self.lines.append(raw.rstrip())
        return done

    def flush(self):
        """A report the agent never closed with HQ_END still counts."""
        block, self.lines = self.lines, None
        return ["\n".join(block)] if block else []


def parse(block):
    """(status, subject, body). An unknown status counts as blocked so a person looks."""
    first, _, rest = block.partition("\n")
    status = "-".join(first.strip()[len(START):].lower().split())
    if status not in STATUSES:
        status = "blocked"
    lines = rest.strip("\n").splitlines()
    subject = ""
    for i, line in enumerate(lines):
        if line.strip().lower().startswith("subject:"):
            subject = line.strip()[len("subject:"):].strip()
            del lines[i]
            break
    body = "\n".join(lines).strip()
    if not subject:
        head, _, body = body.partition("\n")
        subject, body = head.strip(), body.strip()
    return status, subject or "(no subject)", body


def status_of(block):
    return parse(block)[0]


def strip_markers(text):
    """Chat replies show the memo itself, just without the two marker lines."""
    return "\n".join(line for line in text.splitlines() if not is_marker(line))
