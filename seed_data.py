"""Fictional-but-realistic seed week so judges see value instantly.

Dates are relative to first run, so the Today view is always alive.
All people/notes are invented demo data, not anyone's real memories.
"""
from datetime import datetime, timedelta, timezone

from evermind_core import Memory, auto_tag

# (days_ago, kind, text, due_in_days or None, status)
SEED = [
    (6, "note", "Launch checklist brain dump: landing page, waitlist form, demo video, pricing page, tester invites. Demo video is the bottleneck.", None, "open"),
    (6, "person", "Met Maya at the creator meetup — she does video editing for indie launches, fast turnaround, prefers short vertical cuts. Said to send her the raw footage before Friday.", 1, "open"),
    (6, "decision", "Decided: launch price is $19 for the first 500 founders, no payment at waitlist signup. Revisit pricing after tester feedback.", None, "done"),
    (5, "task", "Send Maya the raw launch footage and the shot list", 1, "open"),
    (5, "idea", "Idea: garden streak that never punishes — missed days become rest days and the garden just sleeps. Gaps are rest, not failure.", None, "open"),
    (5, "note", "Tester feedback theme: people love the calm tone, two asked for a widget, one found onboarding too long. Widget is the most requested feature.", None, "open"),
    (5, "link", "Useful pricing teardown for indie apps https://example.com/indie-pricing-teardown — the founder-tier section is gold", None, "open"),
    (4, "task", "Book dentist appointment — tooth sensitivity on the left side", 0, "open"),
    (4, "note", "Dentist appointment confirmed for next Tuesday 9:30am, bring insurance card. Office is on the second floor.", 4, "open"),
    (4, "person", "Talked to Jordan from the running club — he knows email marketing and offered to review the launch email draft.", 2, "open"),
    (4, "decision", "Open decision: decide whether the free tier includes the journal or if journal is a founder perk. Leaning free, trust first.", None, "open"),
    (3, "task", "Finish the onboarding shortening pass — cut from 6 screens to 3", 0, "open"),
    (3, "note", "Groceries running low: eggs, spinach, coffee. Superior market run after the gym.", None, "open"),
    (3, "idea", "What if the mentor character remembers your garden history and comments on real progress, not generic streaks?", None, "open"),
    (3, "note", "Maya replied: launch video rough cut lands Thursday, she wants the emblem file in gold on transparent background.", 1, "open"),
    (2, "task", "Email Jordan the launch email draft for review — follow up if no reply in two days", 2, "open"),
    (2, "decision", "Decided: no guilt mechanics ever. No streak loss, no nagging notifications. This is a brand rule, not a feature toggle.", None, "done"),
    (2, "person", "Met Priya, a habit-tracking researcher — she studies why people quit trackers in week two. Offered to share her interview notes.", 3, "open"),
    (2, "note", "Budget check: domain and hosting renew next month, keep total tools under $40/month until revenue.", None, "open"),
    (2, "task", "Pay the hosting invoice before it auto-renews at the higher tier", 3, "open"),
    (1, "note", "Launch video script v2: hook in first 3 seconds, garden timelapse, end on the emblem. Maya approved the structure.", None, "open"),
    (1, "task", "Record voiceover for the launch video, quiet room, two takes", 1, "open"),
    (1, "idea", "Idea: founding members get a named tree in a shared grove page. Cheap to build, people will screenshot it.", None, "open"),
    (1, "decision", "Open decision: decide whether to launch on Product Hunt the same week as the app store release or stagger by two weeks.", None, "open"),
    (0, "note", "Morning note: sleep was rough, keep today light — one deep work block on the demo, walk after lunch.", None, "open"),
    (0, "task", "Send tester invites to the first 20 waitlist signups", 0, "open"),
    (0, "person", "Mom's birthday is coming up — she mentioned wanting a small herb garden kit. Order by the weekend.", 3, "open"),
    (0, "note", "Hackathon thought: agents sharing one memory is exactly what Evermind demos. Token dashboard is the proof shot.", None, "open"),
]


def seed_memories(now: datetime | None = None) -> list[Memory]:
    now = now or datetime.now(timezone.utc)
    memories = []
    for days_ago, kind, text, due_in, status in SEED:
        created = now - timedelta(days=days_ago, hours=3)
        due = (now + timedelta(days=due_in)).date().isoformat() \
            if due_in is not None else None
        memories.append(Memory(
            text=text, kind=kind, tags=auto_tag(text),
            created_at=created.isoformat(timespec="seconds"),
            due_at=due, status=status, captured_by="seed"))
    return memories
