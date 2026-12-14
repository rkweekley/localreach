"""Vertical campaign playbooks for Cyberal buyer verticals (LR-26).

Five conservative three-step sequences so a campaign does not start from a
blank editor. Each skeleton:

  * uses only merge fields the send worker actually fills (`business_name`,
    `city`, `state`, `category`, `contact_first_name`, `ai_snippet`,
    `booking_url`), with `{{booking_url}}` on its own line so the line drops
    cleanly when BOOKING_URL is unset;
  * keeps timing gentle (intro day 0, follow-up on day 3 to 5, close on day 7
    to 9) and never makes a performance promise;
  * is named "(starting point)" and carries a disclaimer, because these are
    defaults to edit, not proven copy;
  * installs as a draft sequence and is idempotent by (workspace, name), so
    re-running the seed never duplicates sequences or steps.
"""
from __future__ import annotations

import copy

from .db import new_id, utcnow

# Merge fields the send worker fills (see routes_campaigns.py worker ctx and
# ai.resolve_booking). Anything else would ship as a raw token.
MERGE_FIELDS = (
    "business_name",
    "city",
    "state",
    "category",
    "contact_first_name",
    "ai_snippet",
    "booking_url",
)

DISCLAIMER = (
    "Conservative starting point skeletons, not proven cadence or copy. "
    "Read and edit every step for your offer, market, and client before activating."
)

SIGN_OFF = "Thanks,\n[Your name]"


def _steps(*rows: tuple[int, int, str, str]) -> list[dict]:
    return [
        {
            "step_order": order,
            "channel": "email",
            "delay_days": delay,
            "subject_template": subject,
            "body_template": body,
            "variant_of": None,
            "variant_weight": None,
        }
        for order, delay, subject, body in rows
    ]


PLAYBOOKS: list[dict] = [
    {
        "key": "excavation_contractors",
        "vertical": "Excavation & contractors",
        "audience": "Excavation, grading, septic and general contractor crews",
        "taxonomy_categories": ["construction", "landscaping"],
        "send_window": "weekdays_9_16",
        "stop_on_reply": True,
        "steps": _steps(
            (
                1,
                0,
                "{{business_name}} - site work questions in {{city}}",
                "Hi {{contact_first_name}},\n\n"
                "I came across {{business_name}} while looking at {{category}} companies "
                "in {{city}}. [Add one specific observation here - e.g. the job type or "
                "service area they highlight.]\n\n"
                "We help local contractors get more inquiries from their own website "
                "without adding office overhead. If that is worth a look, I can send a "
                "short example.\n\n"
                "{{booking_url}}\n\n" + SIGN_OFF,
            ),
            (
                2,
                4,
                "One thought for {{business_name}}",
                "Hi {{contact_first_name}},\n\n"
                "Following up on my note about {{business_name}}. Here is the short "
                "version: {{ai_snippet}}\n\n"
                "If it is not a fit, tell me and I will not follow up again.\n\n"
                "{{booking_url}}\n\n" + SIGN_OFF,
            ),
            (
                3,
                9,
                "Should I close this out, {{business_name}}?",
                "Hi {{contact_first_name}},\n\n"
                "I will close the loop here so I am not crowding your inbox. If getting "
                "more local inquiries becomes a priority for {{business_name}} in "
                "{{city}}, reply to this note and I will pick it up.\n\n" + SIGN_OFF,
            ),
        ),
    },
    {
        "key": "dental_medical",
        "vertical": "Dental & medical",
        "audience": "Dental practices, medical clinics and private practices",
        "taxonomy_categories": ["dental", "medical_clinic"],
        "send_window": "weekdays_9_16",
        "stop_on_reply": True,
        "steps": _steps(
            (
                1,
                0,
                "{{business_name}} - new patient questions in {{city}}",
                "Hi {{contact_first_name}},\n\n"
                "I looked at {{business_name}} in {{city}}. [Add one specific observation "
                "here - e.g. how new patients currently request appointments or what "
                "information is missing from the site.]\n\n"
                "We help dental and medical practices make it easier for local patients "
                "to book online. Happy to send one short example if it is useful.\n\n"
                "{{booking_url}}\n\n" + SIGN_OFF,
            ),
            (
                2,
                5,
                "A quick idea for {{business_name}}",
                "Hi {{contact_first_name}},\n\n"
                "One small idea for {{business_name}}: {{ai_snippet}}\n\n"
                "If it is not relevant to your practice, reply and I will stop here.\n\n"
                "{{booking_url}}\n\n" + SIGN_OFF,
            ),
            (
                3,
                7,
                "Closing the loop for {{business_name}}",
                "Hi {{contact_first_name}},\n\n"
                "I will stop following up so I am not adding to your inbox. If making it "
                "easier for patients in {{city}} to book becomes a priority, reply and I "
                "will pick this back up.\n\n" + SIGN_OFF,
            ),
        ),
    },
    {
        "key": "restaurants",
        "vertical": "Restaurants",
        "audience": "Independent restaurants and small restaurant groups",
        "taxonomy_categories": ["restaurant", "cafe_bakery"],
        "send_window": "weekdays_9_16",
        "stop_on_reply": True,
        "steps": _steps(
            (
                1,
                0,
                "{{business_name}} - a question about {{city}} diners",
                "Hi {{contact_first_name}},\n\n"
                "I came across {{business_name}} while looking at restaurants in "
                "{{city}}. [Add one specific observation here - e.g. how reservations or "
                "the menu are shown on the site.]\n\n"
                "We help local restaurants turn their website into a direct reservation "
                "and inquiry channel, without relying on third-party fees for every "
                "booking. If that is useful, I can send a short example.\n\n"
                "{{booking_url}}\n\n" + SIGN_OFF,
            ),
            (
                2,
                3,
                "One idea for {{business_name}}",
                "Hi {{contact_first_name}},\n\n"
                "Following up with one idea for {{business_name}}: {{ai_snippet}}\n\n"
                "If now is not the time, just reply and I will stop.\n\n"
                "{{booking_url}}\n\n" + SIGN_OFF,
            ),
            (
                3,
                7,
                "Should I stop here, {{business_name}}?",
                "Hi {{contact_first_name}},\n\n"
                "I will leave it here so I am not filling your inbox. If a simpler way "
                "for {{city}} customers to book a table becomes a priority, reply to this "
                "note and I will pick it up.\n\n" + SIGN_OFF,
            ),
        ),
    },
    {
        "key": "professional_services",
        "vertical": "Professional services",
        "audience": "Law firms, accountants, insurance and consulting firms",
        "taxonomy_categories": ["law_firm", "accounting", "insurance", "consulting"],
        "send_window": "weekdays_9_16",
        "stop_on_reply": True,
        "steps": _steps(
            (
                1,
                0,
                "{{business_name}} - consultation inquiries in {{city}}",
                "Hi {{contact_first_name}},\n\n"
                "I came across {{business_name}} while looking at {{category}} firms in "
                "{{city}}. [Add one specific observation here - e.g. how a prospective "
                "client currently requests a consultation.]\n\n"
                "We help professional services firms make it simpler for local clients "
                "to book a first conversation. If that is relevant, I can send a short "
                "example.\n\n"
                "{{booking_url}}\n\n" + SIGN_OFF,
            ),
            (
                2,
                5,
                "Following up - {{business_name}}",
                "Hi {{contact_first_name}},\n\n"
                "A short follow-up on my note about {{business_name}}: {{ai_snippet}}\n\n"
                "If this is not a priority, reply and I will not follow up again.\n\n"
                "{{booking_url}}\n\n" + SIGN_OFF,
            ),
            (
                3,
                7,
                "Should I close this out, {{business_name}}?",
                "Hi {{contact_first_name}},\n\n"
                "I will close the loop here. If making it easier for clients in {{city}} "
                "to start a conversation with {{business_name}} becomes a priority, reply "
                "and I will pick it up.\n\n" + SIGN_OFF,
            ),
        ),
    },
    {
        "key": "retail",
        "vertical": "Retail",
        "audience": "Independent retail stores and local shops",
        "taxonomy_categories": ["retail_store", "grocery"],
        "send_window": "weekdays_9_16",
        "stop_on_reply": True,
        "steps": _steps(
            (
                1,
                0,
                "{{business_name}} - local shoppers in {{city}}",
                "Hi {{contact_first_name}},\n\n"
                "I came across {{business_name}} while looking at {{category}} shops in "
                "{{city}}. [Add one specific observation here - e.g. whether hours, "
                "directions and products are easy to find on the site.]\n\n"
                "We help local shops give nearby customers a simple way to see what is "
                "in store and get in touch. If that is useful, I can send one short "
                "example.\n\n"
                "{{booking_url}}\n\n" + SIGN_OFF,
            ),
            (
                2,
                4,
                "One idea for {{business_name}}",
                "Hi {{contact_first_name}},\n\n"
                "One small idea for {{business_name}}: {{ai_snippet}}\n\n"
                "If it is not a fit, tell me and I will stop here.\n\n"
                "{{booking_url}}\n\n" + SIGN_OFF,
            ),
            (
                3,
                9,
                "Should I stop here, {{business_name}}?",
                "Hi {{contact_first_name}},\n\n"
                "I will leave it here so I am not crowding your inbox. If a simpler way "
                "for {{city}} shoppers to find {{business_name}} becomes a priority, "
                "reply and I will pick it up.\n\n" + SIGN_OFF,
            ),
        ),
    },
]


def sequence_name(playbook: dict) -> str:
    """Stable, human-readable name; also the idempotency key per workspace."""
    return f"Playbook: {playbook['vertical']} (starting point)"


def public_playbook(playbook: dict) -> dict:
    out = copy.deepcopy(playbook)
    out["sequence_name"] = sequence_name(playbook)
    out["disclaimer"] = DISCLAIMER
    return out


def get_playbook(key: str) -> dict | None:
    return next((p for p in PLAYBOOKS if p["key"] == key), None)


def install(conn, workspace_id: str, keys: list[str] | None = None) -> dict:
    """Install playbooks into a workspace as drafts, idempotently.

    Existing sequences with the same name (in this workspace) are skipped and
    their ids returned, so a re-run reports the same five sequences and writes
    nothing. The caller owns the transaction.
    """
    selected = PLAYBOOKS
    if keys:
        wanted = [k.strip() for k in keys if k and k.strip()]
        known = {p["key"] for p in PLAYBOOKS}
        unknown = [k for k in wanted if k not in known]
        if unknown:
            raise ValueError(f"unknown playbook key(s): {', '.join(unknown)}")
        selected = [p for p in PLAYBOOKS if p["key"] in set(wanted)]

    installed: list[dict] = []
    skipped: list[dict] = []
    for p in selected:
        name = sequence_name(p)
        found = conn.execute(
            "SELECT id FROM sequences WHERE workspace_id = ? AND name = ? "
            "ORDER BY created_at LIMIT 1",
            (workspace_id, name),
        ).fetchone()
        if found:
            skipped.append(
                {
                    "key": p["key"],
                    "sequence_id": found["id"],
                    "name": name,
                    "steps": len(p["steps"]),
                    "reason": "already installed",
                }
            )
            continue

        sid = new_id()
        conn.execute(
            """INSERT INTO sequences (id,workspace_id,name,status,send_window,stop_on_reply,created_at)
               VALUES (?,?,?,'draft',?,?,?)""",
            (
                sid,
                workspace_id,
                name,
                p["send_window"],
                int(p["stop_on_reply"]),
                utcnow(),
            ),
        )
        for s in p["steps"]:
            conn.execute(
                """INSERT INTO sequence_steps (id,sequence_id,step_order,channel,delay_days,
                   subject_template,body_template,variant_of,variant_weight,created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (
                    new_id(),
                    sid,
                    s["step_order"],
                    s["channel"],
                    s["delay_days"],
                    s["subject_template"],
                    s["body_template"],
                    s["variant_of"],
                    s["variant_weight"],
                    utcnow(),
                ),
            )
        installed.append(
            {
                "key": p["key"],
                "sequence_id": sid,
                "name": name,
                "steps": len(p["steps"]),
            }
        )

    return {
        "workspace_id": workspace_id,
        "installed": installed,
        "skipped": skipped,
        "disclaimer": DISCLAIMER,
    }
