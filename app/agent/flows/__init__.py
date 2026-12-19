"""All flows the agent can run, indexed by intent."""

from app.agent import tools
from app.agent.flows.admin import ADMIN_FLOWS
from app.agent.flows.engine import Flow, FlowContext
from app.agent.flows.guest import GUEST_FLOWS
from app.agent.flows.member import MEMBER_FLOWS
from app.agent.texts import help_text

ALL_ROLES = frozenset({"guest", "member", "admin"})


def _help(ctx: FlowContext) -> str:
    """The help text of the current mode."""
    role = ctx.state.get("role", "guest")
    return help_text(role, ctx.member if role == "member" else None)


COMMON_FLOWS = (
    Flow(intent="help", description="what can you do / show the options of my current mode", roles=ALL_ROLES, run=_help),
    Flow(
        intent="ask_policy",
        description="a question about the club: hours, facilities, plans, prices, rules, dress code, classes, freeze or cancellation policy",
        roles=ALL_ROLES,
        run=lambda ctx: ctx.use_tool(
            tools.search_club_policy, question=ctx.state.get("text") or "", history=ctx.state.get("history") or []
        ),
    ),
)

FLOWS: dict[str, Flow] = {flow.intent: flow for flow in (*COMMON_FLOWS, *GUEST_FLOWS, *MEMBER_FLOWS, *ADMIN_FLOWS)}
