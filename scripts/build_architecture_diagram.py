"""Draw the system architecture diagram as SVG (docs/architecture.svg).

Render it to PNG with any browser, e.g.:
    msedge --headless --screenshot=docs/architecture.png --window-size=1820,1110 docs/architecture.svg
"""

from html import escape
from pathlib import Path

OUTPUT = Path(__file__).resolve().parent.parent / "docs" / "architecture.svg"
WIDTH, HEIGHT = 1820, 1110

# (fill, stroke) per kind of element
COLORS = {
    "user": ("#e0f2fe", "#0284c7"),
    "external": ("#fee2e2", "#dc2626"),
    "api": ("#ede9fe", "#7c3aed"),
    "graph": ("#e0e7ff", "#4f46e5"),
    "agent": ("#ffffff", "#94a3b8"),
    "service": ("#dcfce7", "#16a34a"),
    "integration": ("#fef9c3", "#ca8a04"),
    "model": ("#ffedd5", "#ea580c"),
    "plain": ("#f8fafc", "#94a3b8"),
}

parts: list[str] = []


def box(x, y, w, h, title, lines=(), kind="agent", radius=10):
    """A rounded box with a bold title and smaller lines under it."""
    fill, stroke = COLORS[kind]
    parts.append(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="{radius}" fill="{fill}" stroke="{stroke}" stroke-width="1.6"/>')
    total = 1 + len(lines)
    top = y + h / 2 - (total - 1) * 9
    parts.append(f'<text x="{x + w / 2}" y="{top + 5}" class="title">{escape(title)}</text>')
    for i, line in enumerate(lines, start=1):
        parts.append(f'<text x="{x + w / 2}" y="{top + 5 + i * 18}" class="line">{escape(line)}</text>')


def frame(x, y, w, h, label, fill="none", stroke="#94a3b8", dashed=False):
    """A container or layer frame with its label at the top left."""
    dash = ' stroke-dasharray="7 5"' if dashed else ""
    parts.append(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="14" fill="{fill}" stroke="{stroke}" stroke-width="1.4"{dash}/>')
    parts.append(f'<text x="{x + 14}" y="{y + 22}" class="frame">{escape(label)}</text>')


def cylinder(x, y, w, h, title, lines=(), kind="service"):
    """A data store."""
    fill, stroke = COLORS[kind]
    ry = 9
    parts.append(
        f'<path d="M{x},{y + ry} A{w / 2},{ry} 0 0 1 {x + w},{y + ry} V{y + h - ry} A{w / 2},{ry} 0 0 1 {x},{y + h - ry} Z" '
        f'fill="{fill}" stroke="{stroke}" stroke-width="1.6"/>'
    )
    parts.append(f'<path d="M{x},{y + ry} A{w / 2},{ry} 0 0 0 {x + w},{y + ry}" fill="none" stroke="{stroke}" stroke-width="1.6"/>')
    total = 1 + len(lines)
    top = y + h / 2 + 4 - (total - 1) * 9
    parts.append(f'<text x="{x + w / 2}" y="{top + 5}" class="title">{escape(title)}</text>')
    for i, line in enumerate(lines, start=1):
        parts.append(f'<text x="{x + w / 2}" y="{top + 5 + i * 18}" class="line">{escape(line)}</text>')


def arrow(path, label=None, at=None, both=False, dashed=False, anchor="start"):
    """An arrow along an SVG path, with an optional label at a given point."""
    dash = ' stroke-dasharray="6 4"' if dashed else ""
    start = ' marker-start="url(#head-start)"' if both else ""
    parts.append(f'<path d="{path}" fill="none" stroke="#475569" stroke-width="1.5"{dash} marker-end="url(#head)"{start}/>')
    if label:
        x, y = at
        parts.append(f'<text x="{x}" y="{y}" class="edge" text-anchor="{anchor}">{escape(label)}</text>')


# --- Outside the deployment ---
box(180, 70, 250, 56, "Telegram users", ["guests · members · club manager"], "user")
box(520, 70, 250, 56, "Telegram servers", ["Bot API"], "user")
arrow("M430,98 H520", both=True)

# --- Docker Compose ---
frame(40, 160, 1520, 930, "Docker Compose · 4 containers", stroke="#64748b", dashed=True)

frame(395, 190, 500, 92, "telegram-bot container", fill="#f1f5f9")
box(420, 218, 450, 52, "app/bot.py: thin Telegram client", ["long polling · mode keyboard · answer buttons"], "agent")
arrow("M645,126 V218", "updates / replies", (655, 178), both=True)

frame(70, 305, 1050, 650, "backend container", fill="#f1f5f9")
box(330, 340, 540, 64, "app/api.py: FastAPI", ["POST /chat · POST /requests/{id}/decision · GET /health", ], "api")
arrow("M645,270 V340", "HTTP JSON + X-Internal-Token", (655, 298))

frame(95, 430, 1000, 310, "Agent layer · app/agent", fill="#eef2ff", stroke="#6366f1")
box(120, 465, 440, 70, "Chat graph (LangGraph)", ["route → understand → flow_step", "one checkpointed thread per Telegram user"], "graph")
box(630, 465, 440, 70, "Approval graph (LangGraph)", ["notify_manager → wait_for_decision (interrupt)", "one thread per freeze / unfreeze request"], "graph")
arrow("M450,404 L360,465", "handle()", (395, 424), anchor="end")
arrow("M750,404 L840,465", "decide()", (805, 424))

y4 = 585
box(120, y4, 210, 84, "Understanding", ["LLM → structured output", "intent + stated values", "grounding drops the rest"])
box(370, y4, 210, 84, "Flow engine + flows", ["guest · member · admin", "slots · validation · Yes/No", "role permissions in code"])
box(620, y4, 210, 84, "16 LangChain tools", ["app/agent/tools.py", "services and deps come", "in the RunnableConfig"])
box(870, y4, 200, 84, "RAG chain (LCEL)", ["retrieve → model picks", "sentence numbers →", "quote them word for word"])
arrow("M225,535 V585", "1 classify", (233, 563))
arrow("M475,535 V585", "2 run the flow", (483, 563))
arrow("M580,627 H620", "3 invoke", (600, 620), anchor="middle")
arrow("M830,627 H870", "policy", (850, 620), anchor="middle")
arrow("M760,585 V535", "start()", (768, 563))
parts.append('<text x="405" y="712" class="note">The LLM only classifies and chooses: replies come from templates,'
             ' tool results or service messages.</text>')

box(120, 765, 700, 72, "Business services · app/services", ["members · OTP · schedule · bookings · classes · freezes · calendar sync",
                                                              "every rule is checked again here, then the database commit"], "service")
box(845, 765, 250, 72, "Maintenance thread", ["every 15 min: statuses, expiry,", "booking window, sync, PDF index"], "plain")
arrow("M725,669 V765", "4 act", (733, 757))
arrow("M845,801 H820")

box(420, 865, 675, 64, "Integrations · app/integrations", ["SMTP mailer · Telegram gateway · Google Calendar gateway · policy index"], "integration")
arrow("M620,837 V865", "after commit", (628, 856))

# --- Data stores ---
cylinder(120, 975, 290, 82, "SQLite · db_data volume", ["club data · LangGraph checkpoints", "(chats and approvals)"], "service")
arrow("M270,837 V975", "SQLAlchemy", (278, 905))
arrow("M120,500 H84 V1016 H120", "checkpoints", (90, 930), dashed=True)

# --- Model and vector containers (right column) ---
frame(1150, 440, 380, 112, "ollama container", fill="#f1f5f9")
box(1172, 470, 336, 66, "Local LLM and embeddings", ["qwen2.5:7b · nomic-embed-text"], "model")
frame(1150, 600, 380, 112, "chromadb container", fill="#f1f5f9")
cylinder(1172, 628, 336, 70, "ChromaDB", ["policy chunks + vectors"], "model")
box(1172, 760, 336, 62, "Policy PDF (./data)", ["generated from app/policy.py"], "integration")
arrow("M1095,500 H1172", "LLM calls", (1133, 492), anchor="middle")
arrow("M1070,640 L1095,640 L1172,663", "search", (1120, 632), anchor="middle")
arrow("M1340,760 V698", "indexed by the maintenance thread", (1350, 735), dashed=True)

# --- External services ---
box(1600, 830, 200, 56, "Google Calendar API", ["club + member calendars"], "external")
box(1600, 900, 200, 56, "SMTP (Gmail)", ["codes · notices"], "external")
arrow("M1095,880 H1560 L1600,858")
arrow("M1095,912 H1560 L1600,928")
arrow("M1095,896 H1580 V98 H770", "Bot API: request cards and notices", (1180, 90), dashed=True)

svg = f"""<svg xmlns="http://www.w3.org/2000/svg" width="{WIDTH}" height="{HEIGHT}" viewBox="0 0 {WIDTH} {HEIGHT}">
<defs>
  <marker id="head" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="8" markerHeight="8" orient="auto"><path d="M0,0 L10,5 L0,10 z" fill="#475569"/></marker>
  <marker id="head-start" viewBox="0 0 10 10" refX="1" refY="5" markerWidth="8" markerHeight="8" orient="auto"><path d="M10,0 L0,5 L10,10 z" fill="#475569"/></marker>
  <style>
    text {{ font-family: 'Segoe UI', Helvetica, Arial, sans-serif; fill: #0f172a; }}
    .title {{ font-size: 14px; font-weight: 600; text-anchor: middle; }}
    .line {{ font-size: 12.5px; fill: #334155; text-anchor: middle; }}
    .frame {{ font-size: 13px; font-weight: 600; fill: #475569; }}
    .edge {{ font-size: 11.5px; fill: #1e293b; paint-order: stroke; stroke: #ffffff; stroke-width: 4px; }}
    .note {{ font-size: 12px; font-style: italic; fill: #4338ca; text-anchor: middle; }}
    .heading {{ font-size: 22px; font-weight: 600; text-anchor: middle; }}
  </style>
</defs>
<rect width="100%" height="100%" fill="#ffffff"/>
<text x="{WIDTH / 2}" y="40" class="heading">Country Park Assistant · System Architecture</text>
{chr(10).join(parts)}
</svg>
"""

if __name__ == "__main__":
    OUTPUT.parent.mkdir(exist_ok=True)
    OUTPUT.write_text(svg, encoding="utf-8")
    print(f"Wrote {OUTPUT}")
