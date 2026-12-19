"""Guest flows: open a new plan, sign in with a member ID, recover a lost member ID."""

from collections.abc import Callable
from datetime import timedelta
from typing import Optional

from app.agent.flows.engine import Answer, EndFlow, Flow, FlowContext, Outcome, Slot
from app.agent.parsing import parse_plan, parse_yes_no, plan_choice
from app.agent.state import NO, YES
from app.agent.texts import freeze_note, help_text
from app.db.models import Member
from app.policy import OTP_TTL_MINUTES, PLANS, PlanType
from app.services import ServiceError
from app.services.members import require_email
from app.services.otp import OtpAlreadySent
from app.text import mask_email, match_choice

GUEST = frozenset({"guest"})


def send_code(sent_to: str, send: Callable[[], Optional[str]]) -> str:
    """Email a verification code and say so; a code sent moments ago is reused instead of failing the flow."""
    try:
        code = send()
    except OtpAlreadySent:
        return f"We emailed a verification code to {sent_to} less than a minute ago. Please use that code."
    dev = f"\n(Development mode — your code is {code}.)" if code else ""
    return f"We emailed a 6-digit verification code to {sent_to}. It is valid for {OTP_TTL_MINUTES} minutes.{dev}"


def signed_in(member: Member, greeting: str) -> Outcome:
    """The outcome of signing in: the greeting, any freeze note and the member help, in Member mode."""
    text = "\n\n".join(part for part in (greeting, freeze_note(member), help_text("member", member)) if part)
    return Outcome(text, session={"role": "member", "member_id": member.member_id})


def _email(ctx: FlowContext, answer: Answer) -> str:
    """Validate a typed email address."""
    return require_email(answer.text)


# --- Register ---
def _existing_names(ctx: FlowContext) -> list[str]:
    """The member names of the live plans that already use the entered email."""
    return [member.full_name for member in ctx.services.members.live_plans_for_email(ctx.slots["email"])]


def _ask_member_name(ctx: FlowContext) -> str:
    """Ask for the plan holder's name, listing the names this email already uses."""
    names = _existing_names(ctx)
    if names:
        return (
            f"This email already has plan(s) under: {', '.join(names)}. Each plan needs its own member name, "
            "so what member name should this new plan use?"
        )
    return "What is the full name of the plan holder?"


def _ask_plan(ctx: FlowContext) -> str:
    """Ask which plan to open, listing every plan with its access, validity and price."""
    lines = [f"• {plan.label} — {plan.access}, valid {plan.validity_days} days, ${plan.price_usd:,}" for plan in PLANS.values()]
    return "Which plan would you like? Each plan stands on its own:\n" + "\n".join(lines)


def _verify_registration_code(ctx: FlowContext, answer: Answer) -> bool:
    """Check the registration code sent to the email."""
    ctx.services.members.verify_registration_code(ctx.slots["email"], answer.text)
    return True


def _parse_health(ctx: FlowContext, answer: Answer) -> bool:
    """Read the answer to the health declaration; declining ends the registration."""
    approved = parse_yes_no(answer.text)
    if approved is None:
        raise ServiceError("Please answer Yes or No.")
    if not approved:
        raise EndFlow("Opening a plan requires approving the health declaration, so I did not open it. You can start again at any time.")
    return True


def _confirm_registration(ctx: FlowContext) -> str:
    """The confirmation question: the new plan's holder, email, plan, price and validity."""
    plan = PLANS[PlanType(ctx.slots["plan"])]
    valid_until = ctx.services.ctx.today() + timedelta(days=plan.validity_days - 1)
    return (
        "Please confirm your new plan:\n"
        f"• Member name: {ctx.slots['member_name']}\n"
        f"• Email: {ctx.slots['email']}\n"
        f"• Plan: {plan.label} — {plan.access}, ${plan.price_usd:,}, valid until {valid_until}\n"
        "Payment is settled in person at the front desk when you collect your chip. Open the plan?"
    )


def _register(ctx: FlowContext) -> Outcome:
    """Open the plan and sign this Telegram account in to it."""
    member = ctx.services.members.register(
        ctx.slots["email"], ctx.slots["member_name"], PlanType(ctx.slots["plan"]), True, ctx.telegram_user_id
    )
    return signed_in(
        member,
        f"🎉 Your plan is open! Your member ID is {member.member_id} — it matches your physical chip, so please keep it. "
        "Payment is settled at the front desk. You are now signed in.",
    )


REGISTER = Flow(
    intent="register",
    description="open (register) a new plan: monthly membership, annual membership or 10-class studio punch card",
    roles=GUEST,
    slots=(
        Slot("email", "What email address should this plan use? (for example: name@example.com)", _email),
        Slot(
            "member_name",
            _ask_member_name,
            lambda ctx, a: ctx.services.members.check_new_plan_name(ctx.slots["email"], a.text)[1],
            free_text=True,
        ),
        Slot("plan", _ask_plan, lambda ctx, a: str(parse_plan(a.text)), choices=lambda ctx: [plan_choice(p) for p in PLANS]),
        Slot(
            "code",
            "Please enter the verification code.",
            _verify_registration_code,
            prepare=lambda ctx: send_code(ctx.slots["email"], lambda: ctx.services.members.send_registration_code(ctx.slots["email"])),
        ),
        Slot(
            "health",
            "Do you confirm that you are medically fit to exercise and approve the club's health declaration?",
            _parse_health,
            choices=lambda ctx: [YES, NO],
        ),
    ),
    confirm=_confirm_registration,
    run=_register,
)


# --- Sign in ---
def _sign_in_member(ctx: FlowContext) -> Member:
    """The live plan of the entered member ID."""
    return ctx.services.members.get_live(ctx.slots["member_id"])


def _link_this_telegram_account(ctx: FlowContext, answer: Answer) -> bool:
    """Verify the emailed code and link this Telegram account to the plan."""
    ctx.services.members.link_telegram(_sign_in_member(ctx), ctx.telegram_user_id, answer.text)
    return True


def _send_link_code(ctx: FlowContext) -> str:
    """Email a code that verifies this Telegram account for the plan (once per account)."""
    member = _sign_in_member(ctx)
    notice = send_code(mask_email(member.email), lambda: ctx.services.members.send_link_code(member))
    return "For your security, this Telegram account must be verified once for this member ID. " + notice


def _ask_member_id(ctx: FlowContext) -> str:
    """Ask for a member ID, offering the plans this Telegram account is already linked to."""
    plans = ctx.services.members.linked_plans(ctx.telegram_user_id)
    if not plans:
        return "Please send your member ID (for example: MEM-1234ABCD)."
    lines = "\n".join(f"• {member.member_id} — {member.full_name}, {member.plan.label}" for member in plans)
    return f"Which member ID should I sign you in to? This Telegram account is linked to:\n{lines}\nTap one, or send another member ID."


SIGN_IN = Flow(
    intent="sign_in",
    description="sign in (log in) to an existing plan with a member ID",
    roles=GUEST,
    slots=(
        Slot(
            "member_id",
            _ask_member_id,
            lambda ctx, a: ctx.services.members.get_live(a.text).member_id,
            choices=lambda ctx: [member.member_id for member in ctx.services.members.linked_plans(ctx.telegram_user_id)],
        ),
        Slot(
            "code",
            "Please enter the verification code.",
            _link_this_telegram_account,
            needed=lambda ctx: not ctx.services.members.is_linked(_sign_in_member(ctx), ctx.telegram_user_id),
            prepare=_send_link_code,
        ),
    ),
    run=lambda ctx: signed_in(_sign_in_member(ctx), f"Welcome back, {_sign_in_member(ctx).full_name}! You are signed in."),
)


# --- Forgot member ID ---
def _chosen_name(ctx: FlowContext) -> str:
    """The member name whose ID is reset (chosen by the user, or the only plan of the email)."""
    return ctx.slots.get("member_name") or ctx.slots["code"][0]


def _parse_name_choice(ctx: FlowContext, answer: Answer) -> str:
    """Validate the chosen member name against the plans of the email."""
    name = match_choice(answer.text, ctx.slots["code"])
    if not name:
        raise ServiceError(f"Please choose one of: {', '.join(ctx.slots['code'])}.")
    return name


def _reset_id(ctx: FlowContext) -> Outcome:
    """Issue a new member ID for the chosen plan and sign this account in to it."""
    member = ctx.services.members.reset_member_id(ctx.slots["email"], _chosen_name(ctx), ctx.telegram_user_id)
    return signed_in(
        member,
        f"✅ Your new member ID is {member.member_id}. Your previous ID no longer works; your bookings, history and "
        "calendar are linked to the new one. You are now signed in.",
    )


FORGOT_ID = Flow(
    intent="forgot_id",
    description="recover (reset) a lost or forgotten member ID by email verification",
    roles=GUEST,
    slots=(
        Slot("email", "What email address is your plan registered with?", _email),
        Slot(
            "code",  # value: the member names of the email's active plans
            "Please enter the verification code.",
            lambda ctx, a: ctx.services.members.verify_reset_code(ctx.slots["email"], a.text),
            prepare=lambda ctx: send_code(ctx.slots["email"], lambda: ctx.services.members.send_reset_code(ctx.slots["email"])),
        ),
        Slot(
            "member_name",
            "This email has more than one plan. Which member name should get a new ID?",
            _parse_name_choice,
            choices=lambda ctx: list(ctx.slots["code"]),
            needed=lambda ctx: len(ctx.slots["code"]) > 1,
        ),
    ),
    confirm=lambda ctx: (
        f"Issue a new member ID for '{_chosen_name(ctx)}'? The current ID stops working right away; "
        "your bookings and history stay linked to the new ID."
    ),
    run=_reset_id,
)

GUEST_FLOWS = (REGISTER, SIGN_IN, FORGOT_ID)
