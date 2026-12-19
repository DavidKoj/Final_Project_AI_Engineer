"""Build data/country_park_club_policy.pdf from the rules in app/policy.py.

Run: python scripts/build_policy_pdf.py   (requires reportlab, see requirements-dev.txt)
The plan and timetable tables are generated from app.policy, so the PDF always matches the code.
"""

import sys
from collections import defaultdict
from pathlib import Path

from reportlab.lib import colors
from reportlab.lib.enums import TA_LEFT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfgen import canvas
from reportlab.platypus import KeepTogether, ListFlowable, ListItem, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
from reportlab.platypus.flowables import HRFlowable

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.policy import (  # noqa: E402
    BOOKING_WINDOW_DAYS,
    CLASS_DURATION_MINUTES,
    FREEZE_MAX_DAYS,
    FREEZE_MIN_DAYS,
    GYM_MIN_AGE,
    MAX_CLASS_CAPACITY,
    OPENING_HOURS,
    OTP_MAX_ATTEMPTS,
    OTP_RESEND_COOLDOWN_SECONDS,
    OTP_TTL_MINUTES,
    PLANS,
    RECURRING_SCHEDULE,
    REFUND_CUTOFF_HOURS,
    SAUNA_MIN_AGE,
    STUDIO_MIN_AGE,
    WEEKDAY_NAMES,
    PlanType,
)

OUTPUT = ROOT / "data" / "country_park_club_policy.pdf"
FOOTER = "Country Park Health & Fitness Club — Official Club Policy"

TEAL, INK, BODY, MUTED = colors.HexColor("#0f4c5c"), colors.HexColor("#0f172a"), colors.HexColor("#1e293b"), colors.HexColor("#64748b")
RULE, GRID, STRIPE = colors.HexColor("#cbd5e1"), colors.HexColor("#e2e7f0"), colors.HexColor("#f7fafb")
SERIF, SERIF_BOLD, SANS_BOLD = "Times-Roman", "Times-Bold", "Helvetica-Bold"

STYLES = {
    "kicker": ParagraphStyle("kicker", fontName=SANS_BOLD, fontSize=8.5, textColor=TEAL, leading=12, spaceAfter=4),
    "title": ParagraphStyle("title", fontName=SERIF_BOLD, fontSize=21, textColor=INK, leading=26),
    "subtitle": ParagraphStyle("subtitle", fontName=SERIF, fontSize=10.5, textColor=MUTED, leading=14, spaceAfter=6),
    "h1": ParagraphStyle("h1", fontName=SANS_BOLD, fontSize=12.5, textColor=TEAL, leading=16, spaceBefore=12, spaceAfter=2),
    "h2": ParagraphStyle("h2", fontName=SANS_BOLD, fontSize=10, textColor=INK, leading=13, spaceBefore=8, spaceAfter=3),
    "body": ParagraphStyle("body", fontName=SERIF, fontSize=10.5, textColor=BODY, leading=14.5, alignment=TA_LEFT, spaceAfter=4),
    "cell": ParagraphStyle("cell", fontName=SERIF, fontSize=9.5, textColor=BODY, leading=12),
    "cell_bold": ParagraphStyle("cell_bold", fontName=SERIF_BOLD, fontSize=9.5, textColor=INK, leading=12),
    "head": ParagraphStyle("head", fontName=SANS_BOLD, fontSize=9, textColor=colors.white, leading=11),
}
SHORT_DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
SUNDAY_FIRST = (6, 0, 1, 2, 3, 4, 5)


def heading(text: str) -> list:
    """A section heading with a rule under it."""
    return [Paragraph(text, STYLES["h1"]), HRFlowable(width="100%", thickness=0.6, color=RULE, spaceBefore=1, spaceAfter=6)]


def bullets(*items: str) -> ListFlowable:
    """A bulleted list of paragraphs."""
    return ListFlowable(
        [ListItem(Paragraph(item, STYLES["body"]), leftIndent=12, value="•") for item in items],
        bulletType="bullet", start="•", leftIndent=12, bulletFontSize=12, bulletOffsetY=1, bulletColor=BODY,
    )  # fmt: skip


def table(header: list[str], rows: list[list[str]], widths: list[float]) -> Table:
    """A styled table with a header row that repeats on every page."""
    data = [[Paragraph(h, STYLES["head"]) for h in header]]
    data += [[Paragraph(cell, STYLES["cell_bold" if i == 0 else "cell"]) for i, cell in enumerate(row)] for row in rows]
    result = Table(data, colWidths=widths, repeatRows=1)
    style = [
        ("BACKGROUND", (0, 0), (-1, 0), TEAL),
        ("GRID", (0, 0), (-1, -1), 0.5, GRID),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("TOPPADDING", (0, 0), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
        ("LEFTPADDING", (0, 0), (-1, -1), 7),
    ]
    style += [("BACKGROUND", (0, r), (-1, r), STRIPE) for r in range(2, len(data), 2)]
    result.setStyle(TableStyle(style))
    return result


def plan_rows() -> list[list[str]]:
    """The rows of the plans table, built from app.policy."""
    access = {
        PlanType.MONTHLY: "Gym, pools &amp; sauna (group studio classes excluded)",
        PlanType.ANNUAL: "Gym, pools &amp; sauna (group studio classes excluded)",
        PlanType.PUNCH_CARD: "10 group studio class credits (standalone or as a separate plan alongside a membership)",
    }
    rows = []
    for plan_type, plan in PLANS.items():
        validity = f"{plan.validity_days} days" if plan.validity_days % 30 or plan.validity_days == 30 else f"{plan.validity_days // 30} months<br/>({plan.validity_days} days)"
        price = f"${plan.price_usd:,}" + (f"<br/>(${plan.price_usd // 12}/mo)" if plan_type == PlanType.ANNUAL else "")
        rows.append([plan.label.replace(" Membership", "<br/>Membership"), access[plan_type], validity, price])
    return rows

def validity_text() -> str:
    """'The Monthly Membership is valid for 30 days, the Annual Membership for 365 days and the ...'."""
    first, *middle, last = PLANS.values()
    parts = [f"The {first.label} is valid for {first.validity_days} days"]
    parts += [f"the {plan.label} for {plan.validity_days} days" for plan in middle]
    return ", ".join(parts) + f" and the {last.label} for {last.validity_days} days"


def opening_hours_text() -> str:
    """Group consecutive days (Sunday first) with the same hours: 'Sunday–Thursday: 06:00–22:00 | ...'."""
    groups: list[list[int]] = []
    for day in SUNDAY_FIRST:
        if groups and OPENING_HOURS[groups[-1][-1]] == OPENING_HOURS[day]:
            groups[-1].append(day)
        else:
            groups.append([day])
    parts = []
    for days in groups:
        opens, closes = OPENING_HOURS[days[0]]
        names = WEEKDAY_NAMES[days[0]] + (f"–{WEEKDAY_NAMES[days[-1]]}" if len(days) > 1 else "")
        parts.append(f"{names}: {opens:%H:%M}–{closes:%H:%M}")
    return " | ".join(parts)


def class_names_text() -> str:
    """'Zumba, Pilates, ... and Yoga', in timetable order."""
    *names, last = dict.fromkeys(item.class_name.replace("&", "&amp;") for item in RECURRING_SCHEDULE)
    return ", ".join(names) + f" and {last}"


def schedule_rows() -> list[list[str]]:
    """The rows of the weekly timetable, one per class slot, built from app.policy."""
    slots: dict[tuple, list[int]] = defaultdict(list)
    for item in RECURRING_SCHEDULE:
        slots[(item.class_name, item.start, item.room, item.capacity)].append(item.weekday)
    rows = []
    for (name, start, room, capacity), weekdays in slots.items():
        days = " &amp; ".join(SHORT_DAYS[d] for d in sorted(weekdays, key=SUNDAY_FIRST.index))
        rows.append([name.replace("&", "&amp;"), f"{days}, {start:%H:%M}", f"{CLASS_DURATION_MINUTES[name]} min", room, f"Max {capacity}"])
    return rows


def story() -> list:
    """The whole document, in order (every number comes from app.policy)."""
    s = STYLES
    window, cutoff = BOOKING_WINDOW_DAYS, REFUND_CUTOFF_HOURS
    freeze = f"{FREEZE_MIN_DAYS} to {FREEZE_MAX_DAYS} days"
    content = [
        Paragraph("OFFICIAL CLUB POLICY", s["kicker"]),
        Paragraph("Country Park Health &amp; Fitness Club", s["title"]),
        Paragraph("Club Policy, Membership Plans, Studio Punch Card &amp; Facility Rules", s["subtitle"]),
        HRFlowable(width="100%", thickness=1.4, color=TEAL, spaceBefore=2, spaceAfter=4),
        *heading("1. Operating Hours &amp; Facilities"),
        bullets(
            f"<b>Operating Hours:</b> {opening_hours_text()}.",
            "<b>Gym Zone:</b> Cardio machines (treadmills, ellipticals, stationary bikes), free weights, strength machines, "
            f"and functional/stretching area. Minimum age for the gym: {GYM_MIN_AGE} and older.",
            "<b>Pools &amp; Sauna Zone:</b> 25-meter heated indoor pool, seasonal outdoor pool, jacuzzi, and dry/wet saunas. "
            f"The pools have no minimum age. Minimum age for the sauna: {SAUNA_MIN_AGE} and older.",
            "<b>Studio Zone:</b> Group studio classes are held in <b>Studio Room A</b> and <b>Studio Room B</b>, following "
            f"the monthly studio schedule. Minimum age for group studio classes: {STUDIO_MIN_AGE} and older.",
        ),
        *heading("2. Membership Plans &amp; Studio Punch Card"),
        Paragraph(
            "The club offers exactly three plans. Each plan stands on its own: if you wish to have both gym/pool access and "
            "a studio punch card, you open two separate plans.", s["body"],
        ),
        table(["Plan", "Access Included", "Validity", "Price"], plan_rows(), [32 * mm, 80 * mm, 28 * mm, 28 * mm]),
        Spacer(1, 6),
        bullets(
            f"<b>Validity:</b> {validity_text()}. A plan is valid from the day it is opened through the last day of its "
            "validity period (an approved freeze extends it). When a plan's validity ends, the plan expires automatically: it "
            "can no longer be used to sign in, book classes or request a freeze. A new plan can be opened at any time.",
            "<b>Studio credits:</b> Only the 10-Class Studio Punch Card includes group studio classes. A punch card with "
            "no credits left stays valid until its expiry date, but no further classes can be booked with it.",
        ),
        *heading("3. Registration, Payment, Chip ID &amp; Telegram Sign-In"),
        bullets(
            "<b>Where to Register &amp; Pay:</b> Register via the Telegram bot or at the front desk. Payment is settled in "
            "person at the front desk when receiving your physical chip.",
            "<b>Plan Registration:</b> Requires a member name, a selected plan, an email address verified with a one-time "
            "verification code, and health declaration approval. Each plan receives its own unique member ID (matching "
            "your physical chip). If you register using an email address that already has another plan that is active or "
            "frozen, you must enter a different, unique member name for the new plan.",
            f"<b>Verification Codes:</b> Verification codes are sent by email, are valid for {OTP_TTL_MINUTES} minutes, can "
            f"be used once, and are locked after {OTP_MAX_ATTEMPTS} wrong attempts (request a new code to try again). A new "
            f"verification code can be requested once every {OTP_RESEND_COOLDOWN_SECONDS} seconds; until then, the "
            "verification code already sent stays valid.",
            "<b>Telegram Sign-In:</b> Each Telegram account signs in to a member ID once, by entering a verification code "
            "sent to the plan's email. Several Telegram accounts may be linked to the same member ID. Linked Telegram "
            "accounts are signed out automatically when the plan expires, is cancelled, or its member ID is reset.",
            "<b>Chip &amp; Member ID Rules:</b> Every zone entry uses a physical chip. A forgotten chip requires your member "
            "ID plus extra verification details at the front desk. A lost member ID can be reset in the bot (guest mode) "
            "via an email verification code; a new unique member ID is issued, the previous ID stops working immediately, "
            "and your history and bookings stay linked to the new ID. When a member ID is reset, every Telegram account "
            "linked to the previous ID is signed out; the account that made the reset is signed in to the new ID, and any "
            "other account must sign in to the new ID again with a new verification code.",
        ),
        *heading("4. Dress Code &amp; Hygiene Rules"),
        bullets(
            "<b>Gym &amp; Studio:</b> Entry requires a personal towel and closed athletic shoes.",
            "<b>Pools &amp; Sauna:</b> Shower before entering the pools or the sauna, and enter clean. Anyone with long hair "
            "must wear a swim cap in the pool.",
        ),
        *heading("5. Monthly Studio Schedule &amp; Calendar Sync"),
        Paragraph(
            "The studio schedule repeats every month with the same recurring classes. The club offers only six studio "
            f"classes, each with a fixed duration: {class_names_text()}.", s["body"],
        ),
        table(["Class", "Days &amp; Time", "Duration", "Room", "Capacity"], schedule_rows(), [36 * mm, 38 * mm, 22 * mm, 34 * mm, 38 * mm]),
        Spacer(1, 6),
        bullets(
            f"<b>Booking Window:</b> Studio classes can be viewed and booked from the bot up to {window} days ahead. Studio "
            "classes that have already started cannot be booked.",
            "<b>Booking Rules:</b> Booking requires a 10-Class Studio Punch Card that has not expired or been cancelled, "
            "with at least one credit, and uses 1 credit. A member can hold one booking per class. Classes on dates inside "
            "an approved freeze, or after the plan's expiry date, cannot be booked. Full classes cannot be booked.",
            "<b>Calendars:</b> The club schedule calendar shows all active classes. Each member with bookings receives a "
            "personal Google calendar, named after the member name, that shows their upcoming booked classes. Calendars are "
            "read-only views: bookings are made and cancelled only through the Telegram bot. The club's records are the "
            "source of truth; the calendars are synced from them every month, and past classes are removed from personal "
            "calendars.",
        ),
        *heading("6. Schedule Changes &amp; Cancellations by Club Administration"),
        bullets(
            "The club manager may add studio classes, update upcoming classes (class name, instructor, room, date and time, "
            "or maximum capacity) or cancel upcoming classes. A class can be added or moved only to a future date and time, "
            "and a class that has already started can no longer be changed or cancelled.",
            "Every class must be one of the six studio classes with its fixed duration, must start and end within the "
            "operating hours of its day, and may not overlap another class in the same room. Class capacity is between 1 "
            f"and {MAX_CLASS_CAPACITY} participants and cannot be set below the number of members already booked.",
            "A new class is added to the club calendar and to the bot's schedule so members can book it.",
            "When an upcoming class is updated, the club calendar and booked members' personal calendars are updated, and "
            "booked members receive the new details by email and Telegram. If a class is moved to a date inside a booked "
            "member's approved freeze, or after their plan's expiry date, that booking is released, its credit is refunded, "
            "and the member is notified by email and Telegram.",
            "When an upcoming class is cancelled, it is removed from all calendars, its spots are released, booked studio "
            "credits are refunded automatically, and booked members are notified by email and Telegram (including any "
            "cancellation reason).",
        ),
        *heading("7. Freeze &amp; Unfreeze Policy"),
        Paragraph("Plan Freeze Policy (Club Manager Approval Required)", s["h2"]),
        bullets(
            f"Active plans may request a temporary freeze via the Telegram bot by specifying an explicit start date and end "
            f"date (or a number of days), for {freeze} per request. A freeze start date cannot be in the past and must be on "
            "or before the plan's expiry date.",
            "<b>One request at a time:</b> A member may have only one pending request (freeze or unfreeze) at a time. "
            "<b>One freeze at a time:</b> a new freeze can be requested only after the previous approved freeze has ended "
            "(or was ended early by an approved unfreeze).",
            "Every freeze or unfreeze request is decided by the club manager, who is notified immediately. Uploading a "
            "supporting photo or document for a freeze or unfreeze request is optional; attaching one helps the club manager "
            "approve digitally without a visit to the front desk. Even without a document, a freeze or unfreeze request must "
            "first be submitted in the bot; only then can the member visit the front desk to provide documents or explain "
            "the reason in person.",
            "<b>Withdrawal &amp; expiry:</b> A pending freeze or unfreeze request can be withdrawn by the member at any time "
            "before it is decided. A pending freeze request that is still undecided after its start date has passed expires "
            "automatically; the member is notified and may submit a new request. A pending freeze or unfreeze request is "
            "closed automatically when the plan expires or is cancelled.",
            "Once a freeze is approved, the plan is frozen during the approved dates (it becomes frozen when the start date "
            "arrives). The plan's expiry date is extended by the number of approved freeze days. Class bookings inside the "
            "freeze dates are released with their credits refunded, while classes before or after the freeze remain "
            "bookable. The member receives the freeze decision by email and Telegram.",
        ),
        Paragraph("Unfreeze Policy (Club Manager Approval Required)", s["h2"]),
        bullets(
            "A member with an approved freeze (already started or not) may request to end it early via the Telegram bot, "
            "subject to club manager approval (an optional supporting photo or document may be attached). A pending "
            "unfreeze request expires automatically if the freeze ends before it is decided.",
            "Once an unfreeze is approved, the freeze ends and the plan returns to active status. Unused freeze days are "
            "deducted from the earlier validity extension, and any bookings after the new expiry date are released with "
            "their credits refunded. Spots released during the freeze are not held, so the member must book again any "
            "classes they wish to attend. The member receives the unfreeze decision by email and Telegram.",
        ),
        *heading("8. Cancellations"),
        Paragraph("Plan Cancellation", s["h2"]),
        bullets(
            "Members may cancel a monthly membership, annual membership or 10-class studio punch card at any time via the "
            "Telegram bot or the front desk.",
            "Plan cancellation takes effect immediately: the plan is cancelled in full and cannot be used to sign in, the physical "
            "chip is deactivated, all future studio bookings are cancelled and their spots released (no studio credits are "
            "returned: the punch card's unused credits are listed in the confirmation email), the member's personal "
            "calendar is deleted, any freeze is cleared and any pending request is closed, linked Telegram accounts are "
            "signed out, no further class notices are sent, and a confirmation email is sent. Any monetary refund or "
            "remaining balance settlement is handled in person at the front desk.",
        ),
        KeepTogether([
            Paragraph("Studio Class Cancellation (10-Class Studio Punch Card)", s["h2"]),
            bullets(
                "Members may cancel a booked studio class via the Telegram bot or the front desk until the class starts.",
                f"Cancelling a booked studio class at least {cutoff} hours before the class start time refunds 1 studio "
                f"credit. Studio class cancellations less than {cutoff} hours before the class do not qualify for a refund. "
                "Whenever a member cancels a booked studio class, the spot is released and the class is removed from the "
                "member's personal calendar.",
            ),
        ]),
    ]  # fmt: skip
    return content


class NumberedCanvas(canvas.Canvas):
    """Adds the footer with 'Page X of Y' once the total page count is known."""

    def __init__(self, *args, **kwargs):
        """Start with no saved pages."""
        super().__init__(*args, **kwargs)
        self._pages = []

    def showPage(self):
        """Save the finished page instead of writing it, so the total page count is known at the end."""
        self._pages.append(dict(self.__dict__))
        self._startPage()

    def save(self):
        """Write every saved page with its 'Page X of Y' footer, then the file."""
        for page in self._pages:
            self.__dict__.update(page)
            self._footer(len(self._pages))
            super().showPage()
        super().save()

    def _footer(self, total: int) -> None:
        """Draw the footer: a rule, the club line and the page number."""
        width, _ = A4
        self.setStrokeColor(GRID)
        self.setLineWidth(0.5)
        self.line(18 * mm, 16 * mm, width - 18 * mm, 16 * mm)
        self.setFont(SERIF, 8.5)
        self.setFillColor(MUTED)
        self.drawString(18 * mm, 11 * mm, FOOTER)
        self.drawRightString(width - 18 * mm, 11 * mm, f"Page {self._pageNumber} of {total}")


def main() -> None:
    """Build the PDF into data/."""
    document = SimpleDocTemplate(
        str(OUTPUT), pagesize=A4, leftMargin=18 * mm, rightMargin=18 * mm, topMargin=16 * mm, bottomMargin=22 * mm,
        title="Country Park Health & Fitness Club — Official Club Policy", author="Country Park Health & Fitness Club",
    )  # fmt: skip
    document.build(story(), canvasmaker=NumberedCanvas)
    print(f"Wrote {OUTPUT}")


if __name__ == "__main__":
    main()
