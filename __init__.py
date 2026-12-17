"""Career Coach — a protoAgent showcase plugin.

A career coach and job-hunt copilot. It coaches (strategy, mock interviews, honest
CV feedback, offer evaluation, salary negotiation, decisions) and, when you ask, it
executes (evaluate a posting, tailor the CV + cover letter, prep the interview).

This repo is a **deep-dive reference** for the plugin system — it exercises the full
contribution surface in one place:

  • SKILL.md skills (progressive disclosure, with sub-files)  → skills/            (auto-loaded)
  • a static-DAG workflow (the autonomous "apply" pipeline)   → workflows/apply.yaml (auto-loaded)
  • a delegate subagent crew (research → evaluate → write)    → register_subagent
  • agent tools + a tunable Knobs control surface (the rubric)→ register_tools + graph.sdk.Knobs
  • a live job source (JSearch / Remotive)                    → careercoach_search_jobs + search/jobsource.py
  • an opt-in background job-watch + a goal verifier          → register_surface + supervise · register_goal_verifier
  • a console rail view (the Career Coach dashboard)          → register_router + manifest views:
  • config / secrets / Settings fields                        → manifest + registry.config (ADR 0019)
  • event-bus topics (rail notification dots)                 → registry.emit (ADR 0039)

Adapted, with credit, from Mads Lorentzen's ``ai-job-search`` (MIT) — see CREDITS.md.
The prompt-engineering IP (fit rubric, writing-style discipline, upskill gap analysis)
is ported; the LaTeX toolchain is replaced by a print-correct HTML artifact (the resume skill); and the
whole thing is reframed around coaching.

Host imports (``graph.*``) stay **lazy and guarded** so the plugin loads and its tests
run with no protoAgent present (the host-free testkit stubs the host and the guards let
the core register anyway).
"""

from __future__ import annotations

import hashlib
import json as _json
import logging
from pathlib import Path
from typing import Annotated, Any

from langchain_core.tools import tool

try:  # the graph state a tool reads the conversation from (answer provenance, verify's own read)
    from langgraph.prebuilt import InjectedState
except Exception:  # noqa: BLE001 — host-free without langgraph: the tools still load
    InjectedState = None  # type: ignore[assignment]

# NOTE: relative imports (`from . import state`) are kept LAZY, inside the functions that
# use them — a standalone plugin's root __init__.py is imported *bare* by pytest during
# collection (not as a package), and a top-level relative import fails there. The host-free
# testkit loads this as a real package, so the lazy imports resolve fine at register() time.

log = logging.getLogger("protoagent.plugins.careercoach")


def register(registry) -> None:
    """Entry point (ADR 0018) — called once at load with a PluginRegistry.

    The DEFAULT tool surface is lean (S4b): ~12 merged tools around the core loop — find roles →
    evaluate → apply kit → track → interview prep. Each pre-consolidation ("legacy") tool name stays
    reachable behind ``extended_tools`` (default off), registered as a thin wrapper over the SAME
    implementation, so existing schedules and prompts that name the old tools keep working. One
    always-on tool is NOT a legacy wrapper: ``careercoach_read_sources`` — a read-only view the
    delegate crew grounds on (see ``_register_delegate_read_tool``). The browser-fill tools (plan_fill,
    verify_fill, handoff, request_submit) register only when ``browser_fill`` (S3a) enables at least one
    ATS; the submit-gate middleware is unchanged."""
    cfg = registry.config  # this plugin's resolved config + secrets (ADR 0019)
    extended = _as_bool(cfg.get("extended_tools", False))
    from .applying.ats import any_fill_enabled

    fill_on = any_fill_enabled(cfg.get("browser_fill", "") or "")

    _register_tracker_tools(registry, extended)
    _register_apply_kit_tool(registry)
    search_jobs = _register_jobsearch_tool(registry, cfg, extended)
    scan_boards = _register_hunt_tools(registry, cfg, extended)
    _register_find_roles_tool(registry, scan_boards, search_jobs)
    _register_settings_tool(registry)  # get/set the search + watch config keys (lean default surface)
    get_profile, read_profile = _register_packet_tools(registry, cfg, extended)
    get_answers = _register_answers_tools(registry, extended)
    # The delegate crew reads the verified record through this one read-only tool, so it can ground a
    # score or a draft in the DEFAULT config without holding any write-capable tool (see below).
    _register_delegate_read_tool(registry, get_profile, read_profile, get_answers)
    if fill_on:  # browser fill is opt-in per ATS (S3a); off → the apply kit is the path
        _register_formfill_tools(registry)
    _register_prepare_tool(registry)
    _register_submit_gate(registry, fill_on)
    if fill_on:
        _register_handoff(registry)
    _register_rubric_knobs(registry)
    _register_subagents(registry)
    _register_profile_middleware(registry)
    _register_views(registry, cfg)
    _register_job_watch(registry, cfg)

    # skills/ and workflows/ auto-load from their conventional dirs — no call needed.
    log.info(
        "[careercoach] registered: lean default surface (find_roles + profile + track + answers + "
        "role_packet + apply kit + digest + watchlist + log_contact + settings), browser-fill tools %s, legacy "
        "surface %s, submit gate, rubric knobs, crew, profile injection, dashboard, watch",
        "on" if fill_on else "off",
        "on" if extended else "off",
    )


def _as_bool(value) -> bool:
    """Config booleans can arrive as real bools or strings (env/UI). Normalize."""
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "on")


# ── agent tools: the application tracker ──────────────────────────────────────
MARKET_ROLE_CAP = 6  # a market search over the target roles runs one search per role, this many at most
INBOX_LIST_CAP = 30  # enough to triage in one turn; the view shows the rest


def _promote_inbox_item(item: dict, via: str = "") -> dict:
    """Keep an inbox card: a `considering` pipeline row carrying its reason and posting evidence. An
    existing application is left exactly as it is. The card's score is a quick triage score
    (``search/fitscore.py``), not the rubric, so `fit_score` stays 0 (unscored) until the role is
    actually evaluated."""
    from .record import state
    from .search import watchlist as wl

    row = state.track_application(
        company=item.get("company") or "",
        role=item.get("title") or "",
        status="considering",
        notes=item.get("reason") or "",
        source=item.get("apply_url") or item.get("url") or "",
        posting={k: item.get(k) for k in ("title", "location", "snippet", "url", "apply_url", "posted")},
        insert_only=True,
    )
    wl.mark_kept(item["id"])
    from .search import triage

    triage.record("keep", [item], via=via)
    return row


def _show_card(card: dict) -> str:
    """One inbox card in full: what it is, the quick score and why, where to apply, and the posting
    text the board sent, so the coach never has to open a page that refuses automated reads."""
    from .search.resolve import blocked

    head = [
        f"{card.get('title', '')} @ {card.get('company', '')}",
        f"Location: {card.get('location') or 'unknown'}",
    ]
    if card.get("comp"):
        head.append(f"Pay: {card['comp']}")
    if card.get("posted"):
        head.append(f"Posted: {str(card['posted'])[:10]}")
    head.append(f"Fit (quick triage score, not the rubric): {card.get('score', 0)}")
    if card.get("reason"):
        head.append(f"Why: {card['reason']}")
    if card.get("apply_url"):
        head.append(f"Apply on the company's own page: {card['apply_url']}")
        if blocked(card.get("url", "")):
            head.append(f"Listed on: {card.get('url', '')} (that page blocks automated reads; use the link above)")
    elif blocked(card.get("url", "")):
        why = {
            "no title": "the company's own job board doesn't list this title",
            "no board": "the company has no Ashby/Greenhouse/Lever/SmartRecruiters/Dover board we could find",
        }.get(card.get("ats_lookup") or "", "the company's own board wasn't looked up for this card")
        head.append(
            f"Listed on: {card.get('url', '')}. That page blocks automated reads, and {why}. The text below "
            "is the full posting from the board's API; to apply, find the role on the company's careers "
            "page (or the operator opens the link above in their own browser)."
        )
    else:
        head.append(f"Posting: {card.get('url', '')}")
    head.append(f"inbox_id: {card.get('id', '')}")
    text = card.get("description") or card.get("snippet") or ""
    if not card.get("description"):
        text = (
            text + "\n\n(Only a short excerpt is on file for this card; it was queued before full postings were kept.)"
        ).strip()
    return "\n".join(head) + "\n\n" + text


def _loose_id(jid: str) -> str:
    """An inbox id with only its TRACKING parameters (utm_*) and a trailing slash dropped. Other query
    parameters stay: an HN card's whole identity is its ``item?id=N``."""
    from urllib.parse import parse_qsl, urlencode

    base, _, query = (jid or "").strip().partition("?")
    kept = [(k, v) for k, v in parse_qsl(query, keep_blank_values=True) if not k.lower().startswith("utm_")]
    return (base.rstrip("/") + ("?" + urlencode(kept) if kept else "")).lower()


def _inbox_card(inbox_id: str, company: str, role: str) -> dict | None:
    """The inbox card named by id, or by company + role. Raises on an unreadable inbox."""
    from .search import watchlist as wl
    from .record.companies import company_key, role_key

    cards = wl.inbox_for_view()
    wanted = (inbox_id or "").strip()
    if wanted:
        hit = next((j for j in cards if j.get("id") == wanted), None)
        if hit is None:  # an id copied without its tracking query (?utm_source=api) or a trailing slash
            loose = _loose_id(wanted)
            hit = next((j for j in cards if _loose_id(j.get("id", "")) == loose), None)
        return hit
    key = (company_key(company or ""), role_key(role or ""))
    return next((j for j in cards if (company_key(j.get("company", "")), role_key(j.get("title", ""))) == key), None)


def _register_tracker_tools(registry, extended: bool) -> None:
    from .record import state
    from .search import watchlist as wl

    @tool
    def careercoach_track_application(
        company: str,
        role: str,
        fit_score: int = 0,
        status: str = "considering",
        notes: str = "",
        source: str = "",
    ) -> str:
        """Record or update a job in the pipeline: company, role, 0-100 fit score, status
        (considering/preparing/applied/interviewing/offer/rejected/passed), notes, and `source` (posting URL)."""
        try:
            row = state.track_application(
                company=company, role=role, fit_score=fit_score, status=status, notes=notes, source=source
            )
        except state.StoreUnreadable as e:
            return f"Not tracked: {e}"
        warn = ""
        active = state.active_at_company(company)
        if status in state.ACTIVE and len(active) > state.COMPANY_CAP:
            warn = (
                f"\nHeads-up: that's {len(active)} live applications at {company} "
                f"({'; '.join(r['role'] for r in active[:5])}). Recruiters see them all in one ATS, and many "
                "cap repeat applicants — keep it to the best-fit roles there and ask a contact for a referral instead."
            )
        try:
            registry.emit("application_tracked", {"company": company, "role": role, "status": status})
        except Exception:  # noqa: BLE001 — the event bus is best-effort chrome
            pass
        n = len(state.load_applications())
        return (
            f"Tracked {row['role']} @ {row['company']} (fit {row.get('fit_score', 0)}, {status}). "
            f"{n} role(s) in your pipeline.{warn}"
        )

    @tool
    def careercoach_list_applications(status: str = "") -> str:
        """List the jobs in the pipeline, optionally filtered by status."""
        rows, err = state.load_applications_checked(status=status or None)
        if err:
            return f"Your pipeline file {state._path()} is unreadable ({err}), so I can't list it — tell the operator."
        if not rows:
            return (
                'Your pipeline is empty — paste me a posting, or track a role with careercoach_track(action="track").'
            )
        return "\n".join(
            f"- {r['role']} @ {r['company']} — fit {r.get('fit_score', 0)}, {r.get('status', '?')}, {r.get('date', '?')}"
            + (f" · {r['source']}" if r.get("source") else "")
            for r in rows
        )

    @tool
    def careercoach_track(
        action: str = "track",
        company: str = "",
        role: str = "",
        fit_score: int = 0,
        status: str = "",
        notes: str = "",
        source: str = "",
        app_id: str = "",
        inbox_id: str = "",
        reason: str = "",
    ) -> str:
        """Manage your application pipeline and the new-roles inbox. action: "track" (record or update a
        role — company, role, 0-100 fit_score, status considering/preparing/applied/interviewing/offer/
        rejected/passed, notes, source posting URL; tracking a role clears its inbox card); "list" (show
        the pipeline, optional `status` filter); "move" (move an application to `status` — name it by
        `app_id`, or by `company` + `role`); "inbox" (show new roles waiting for a decision, best fit
        first); "show" (one inbox card in full — the whole posting text and where to apply; use it
        instead of fetching a himalayas.app link, which blocks automated reads); "keep" (add
        an inbox card to the pipeline) and "dismiss" (drop a card for good) — name the card by `inbox_id`,
        or by `company` + `role`. When the operator says why they are dismissing a role, pass it as
        `reason`: wrong_role, level, stack, location, pay, company, recruiter, stale, duplicate or other
        (with `notes` for their words); it is logged so the search can be tuned. "triage_report" (what
        was kept and dismissed, the reasons, keep rates by source and target role, and what that
        suggests changing). Defaults to "track"."""
        act = (action or "track").strip().lower()
        if act == "inbox":
            try:
                cards = wl.inbox_for_view()
            except wl.StoreUnreadable as e:
                return f"Can't read the inbox: {e}"
            if not cards:
                return "The inbox is empty: no new roles are waiting for a decision."
            cards = sorted(cards, key=lambda j: -int(j.get("score") or 0))
            lines = [
                f"- {j.get('title', '')} @ {j.get('company', '')} — fit {j.get('score', 0)}"
                + (f" ({j['reason']})" if j.get("reason") else "")
                + f", {j.get('location') or 'location unknown'}"
                + (f", apply: {j['apply_url']}" if j.get("apply_url") else "")
                + f", inbox_id: {j.get('id', '')}"
                for j in cards[:INBOX_LIST_CAP]
            ]
            more = len(cards) - len(lines)
            tail = f"\n{more} more in the Career Coach view." if more > 0 else ""
            return (
                f"{len(cards)} new role(s), best fit first (a quick triage score, not the rubric; "
                'action="show" reads one posting in full):\n' + "\n".join(lines) + tail
            )
        if act == "show":
            try:
                card = _inbox_card(inbox_id, company, role)
            except wl.StoreUnreadable as e:
                return f"Can't read the inbox: {e}"
            if card is None:
                named = inbox_id or " / ".join(x for x in (company, role) if x) or "nothing"
                return f'No inbox card matches {named}. Use action="inbox" to see what is waiting.'
            return _show_card(card)
        if act == "triage_report":
            from .search import triage

            roles = _live_target_roles(registry)
            month = triage.report(triage.entries(days=30), roles)
            everything = triage.report(triage.entries(), roles)
            out = triage.format_report(month, days=30)
            if everything["decisions"] > month["decisions"]:
                rate = round(everything["keep_rate"] * 100)
                out += f"\n\nAll time: {everything['decisions']} decisions, {everything['kept']} kept ({rate}%)."
            return out
        if act in ("keep", "dismiss"):
            try:
                if act == "dismiss" and reason:
                    from .search import triage

                    try:
                        triage.normalize_reason(reason)
                    except ValueError as e:
                        return f"{e}. Nothing was dismissed."
                card = _inbox_card(inbox_id, company, role)
                if card is None:
                    named = inbox_id or " / ".join(x for x in (company, role) if x) or "nothing"
                    return f'No inbox card matches {named}. Use action="inbox" to see what is waiting.'
                label = f"{card.get('title', '')} @ {card.get('company', '')}"
                if act == "dismiss":
                    wl.dismiss([card["id"]], reason=reason, note=notes if reason else "", via="chat")
                    event = ("inbox_changed", {"action": "dismiss", "id": card["id"]})
                    reply = f"Dismissed {label}. It won't come back."
                    if reason:
                        reply += " Reason logged."
                else:
                    row = _promote_inbox_item(card, via="chat")
                    event = (
                        "application_tracked",
                        {
                            "company": row.get("company", ""),
                            "role": row.get("role", ""),
                            "status": row.get("status", ""),
                        },
                    )
                    reply = f"Kept {label}: it's in the pipeline as {row.get('status', 'considering')}."
            except (state.StoreUnreadable, wl.StoreUnreadable) as e:
                return f"Not changed: {e}"
            try:
                registry.emit(*event)
            except Exception:  # noqa: BLE001 — the event bus is best-effort chrome
                pass
            return reply
        if act == "track":
            return careercoach_track_application.invoke(
                {
                    "company": company,
                    "role": role,
                    "fit_score": fit_score,
                    "status": status or "considering",
                    "notes": notes,
                    "source": source,
                }
            )
        if act == "list":
            return careercoach_list_applications.invoke({"status": status})
        if act == "move":
            aid = (app_id or "").strip()
            try:
                if not aid:
                    row0 = state._find(state.load_applications(), (company or "").strip(), (role or "").strip())
                    if row0 is None:
                        return "To move a role, give its app_id (or the company and role) — none matched the pipeline."
                    aid = row0["id"]
                row = state.move(aid, (status or "").strip())
            except state.StoreUnreadable as e:
                return f"Not moved: {e}"
            except ValueError as e:
                return str(e)
            except KeyError as e:
                return str(e.args[0]) if e.args else str(e)
            try:
                registry.emit(
                    "application_tracked",
                    {"company": row.get("company", ""), "role": row.get("role", ""), "status": row.get("status", "")},
                )
            except Exception:  # noqa: BLE001 — the event bus is best-effort chrome
                pass
            return f"Moved {row.get('role', '')} @ {row.get('company', '')} to {row.get('status', '?')}."
        return (
            f'Unknown action {action!r} — use "track", "list", "move", "inbox", "show", "keep", "dismiss" '
            'or "triage_report".'
        )

    registry.register_tool(careercoach_track)
    if extended:  # legacy names, reachable behind extended_tools — same implementations
        registry.register_tools([careercoach_track_application, careercoach_list_applications])


# ── agent tool: the apply kit (the default apply path — the coach prepares, the operator files) ─
# The settled default is an APPLY KIT: the coach readies the tailored résumé, a cover letter when
# the posting asks for one, and every form answer; the operator fills the form themselves. Nothing
# auto-submits. The kit lives on the application row (state.set_kit) so what was prepared stays with
# the application. One-off answers are stored as DRAFT and never copied into a confirmed field.
def _parse_kit_answers(src: str | dict | None) -> tuple[list[dict], str | None]:
    """Parse a one-off-answers source into kit DRAFT entries. ``src`` is a JSON object STRING, an
    object/dict passed through directly, or empty/None. Returns ``(entries, error)``: on a non-empty
    result, ``entries`` are ``[{key, label, value, status: "draft"}]``; on bad input, ``error`` is a
    ready-to-return refusal and the caller writes nothing. Accepting a dict (not only a string) is
    why S5c's answers were dropped — a model that passed an object got an empty kit."""
    if src is None:
        return [], None
    if isinstance(src, str):
        text = src.strip()
        if not text:
            return [], None
        try:
            data = _json.loads(text)
        except ValueError as e:
            return (
                [],
                f'Apply kit not saved: answers_json isn\'t valid JSON ({e}). Pass an object like {{"Why us?": "..."}}.',
            )
    elif isinstance(src, dict):
        data = src
    else:
        return [], "Apply kit not saved: answers_json must be a JSON object mapping a form question to an answer."
    if not isinstance(data, dict):
        return [], "Apply kit not saved: answers_json must be a JSON object mapping a form question to an answer."
    entries = [
        {"key": str(k), "label": str(k), "value": "" if v is None else str(v), "status": "draft"}
        for k, v in data.items()
    ]
    return entries, None


def _join_plain(items: list[str]) -> str:
    """Join a short list into plain prose: ``a``; ``a and b``; ``a, b and c``."""
    items = [i for i in items if i]
    if not items:
        return "nothing"
    if len(items) == 1:
        return items[0]
    return ", ".join(items[:-1]) + " and " + items[-1]


def _register_apply_kit_tool(registry) -> None:
    from .record import state

    @tool
    def careercoach_save_apply_kit(
        company: str,
        role: str,
        resume_path: str | None = None,
        resume_version: str | None = None,
        cover_letter: str | None = None,
        cover_letter_needed: bool | None = None,
        answers_json: str | dict | None = "",
        no_form_questions: bool | None = None,
        answers: str | dict | None = None,
    ) -> str:
        """Save the apply kit for one role onto its pipeline row and move a Saved row to `preparing`. Call this LAST,
        once all three parts exist — in order: (1) render the tailored résumé with careercoach_render_resume and keep
        the PDF path it returns; (2) write the cover letter if the posting asks for one; (3) collect the form answers
        with careercoach_answers — THEN call this with all three. The operator files the form themselves; nothing is
        submitted.

        Arg shapes: `resume_path` is the filesystem path to the rendered résumé PDF and `resume_version` its label;
        `cover_letter` is the letter TEXT (pass `cover_letter_needed=false` when the posting asks for no letter);
        `answers_json` is a JSON object (or a dict) mapping each form question to its answer, e.g. {"Why us?": "..."},
        stored as DRAFT (shown to the operator, never used as a confirmed answer) — `answers` is an accepted alias for
        it; set `no_form_questions=true` when the posting has no form questions. Tracks the role as `preparing` if it
        isn't in the pipeline yet. Omitted or null résumé/cover-letter fields preserve saved values; pass an empty
        string to clear a field or false to clear the cover-letter-needed flag.

        The saved kit is validated: a complete kit (résumé PDF that exists on disk, a cover letter or
        cover_letter_needed=false, and at least one answer or no_form_questions=true) is reported saved; a partial or
        empty kit is saved as a DRAFT that names what is still missing and how to finish it — it is never an error."""
        company_s, role_s = (company or "").strip(), (role or "").strip()
        # `answers_json` is the documented name; `answers` is an accepted alias (a model that names the
        # tool's one-off answers "answers" shouldn't silently drop them). Prefer whichever is non-empty,
        # answers_json first. Both accept a JSON string OR an object/dict passed through directly.
        src = answers_json
        if (src is None or (isinstance(src, str) and not src.strip())) and answers is not None:
            src = answers
        answer_entries, answers_err = _parse_kit_answers(src)
        if answers_err:
            return answers_err
        try:
            row = state._find(state.load_applications(), company_s, role_s)
            if row is None:
                # not in the pipeline yet — track it as `preparing` so the kit has a row to live on
                row = state.track_application(company=company_s, role=role_s, status="preparing")
            app_id = row["id"]
            parts: dict = {}
            if resume_path is not None or resume_version is not None:
                parts["resume"] = {"built": state._today()}
                if resume_path is not None:
                    parts["resume"]["path"] = resume_path.strip()
                if resume_version is not None:
                    parts["resume"]["version"] = resume_version.strip()
            if cover_letter is not None or cover_letter_needed is not None:
                parts["cover_letter"] = {}
                if cover_letter is not None:
                    parts["cover_letter"]["text"] = cover_letter
                if cover_letter_needed is not None:
                    parts["cover_letter"]["needed"] = cover_letter_needed
            if answer_entries:
                parts["answers"] = answer_entries
            if no_form_questions is not None:  # omitted → preserved; set → stored on the kit
                parts["no_form_questions"] = no_form_questions
            saved = state.set_kit(app_id, **parts)
        except state.StoreUnreadable as e:
            return f"Apply kit not saved: {e}"
        except Exception as e:  # noqa: BLE001 — a tool never raises
            return f"Apply kit not saved: {e}"
        # a Saved (considering) row is now being readied → move it to preparing with a history entry.
        # The kit is already stored, so a failure here must not be reported as a lost kit.
        if saved.get("status") == "considering":
            try:
                saved = state.move(app_id, "preparing")
            except Exception as e:  # noqa: BLE001 — a tool never raises
                return (
                    f"Saved the apply kit, but couldn't move the role to preparing: {e}. "
                    "The kit is stored; move the card on the board, or try again."
                )
        try:
            registry.emit(
                "application_tracked",
                {"company": saved.get("company", ""), "role": saved.get("role", ""), "status": saved.get("status", "")},
            )
        except Exception:  # noqa: BLE001 — the event bus is best-effort chrome
            pass
        who = f"{saved.get('role', role_s)} @ {saved.get('company', company_s)}"
        kit = saved.get("kit") or {}
        missing = kit.get("missing") or []
        if kit.get("status") == "complete" and not missing:
            pieces: list[str] = []
            if kit.get("resume"):
                v = kit["resume"].get("version", "")
                pieces.append(f"résumé {v}" if v else "résumé")
            cover = kit.get("cover_letter") or {}
            if str(cover.get("text") or "").strip():
                pieces.append("cover letter")
            elif cover.get("needed") is False:
                pieces.append("no cover letter (not requested)")
            if kit.get("answers"):
                pieces.append(f"{len(kit['answers'])} draft answer(s)")
            elif kit.get("no_form_questions"):
                pieces.append("no form questions")
            what = ", ".join(pieces) or "kit"
            return (
                f"Saved the apply kit for {who} ({what}; status {saved.get('status', '?')}). "
                "Draft answers are shown to the operator and never fill a form until confirmed — the operator files "
                "the application themselves."
            )
        steps: list[str] = []
        for part in missing:
            if part == "résumé (no path)":
                steps.append("render the résumé with careercoach_render_resume and pass its PDF path")
            elif part.startswith("résumé (file not found: "):
                steps.append(
                    "no file exists at that résumé path; re-render with careercoach_render_resume "
                    "and pass the real PDF path"
                )
            elif part == "cover letter":
                steps.append("write the cover letter (or set cover_letter_needed=false)")
            elif part == "answers":
                steps.append("collect answers with careercoach_answers (or set no_form_questions=true)")
        return (
            f"Apply kit saved as a DRAFT — not ready: {who} still needs {_join_plain(missing)}. "
            f"Next steps: {'; '.join(steps)}. Then save again."
        )

    registry.register_tool(careercoach_save_apply_kit)


# ── agent tool: live job search (the real job source, Phase 3) ────────────────
# The default surface reaches this through careercoach_find_roles(source="market"); the standalone
# name registers behind extended_tools. Either way the returned tool is handed to find_roles so the
# merged tool reuses this code path as-is.
def _register_jobsearch_tool(registry, cfg, extended: bool):
    @tool
    async def careercoach_search_jobs(
        query: str, location: str = "", remote: bool = False, limit: int = 10, source: str = ""
    ) -> str:
        """Search live job postings for `query` (title, skill or role), optionally by `location` or `remote`-only.
        `source` accepts comma-separated names or "all" (keyless plus RapidAPI if keyed;
        "all,openwebninja" selects that vendor). Single sources (default: Settings): "himalayas" (keyless remote board), "hn" (this month's HN 'Who is hiring?'),
        "jobicy" / "weworkremotely" / "remoteok" (keyless feeds of recent remote roles),
        "jsearch" (Google for Jobs via RapidAPI; needs a RapidAPI key), "openwebninja" (JSearch via OpenWeb Ninja; needs its key). For watched companies, careercoach_scan_boards is fresher."""
        from .search import jobsource
        from .search import watchlist as _wl

        _month_limit = _wl.monthly_limit(cfg)
        try:
            result = await jobsource.search_jobs(
                query,
                location=location,
                remote=remote,
                limit=limit,
                api_key=cfg.get("jobs_api_key", ""),
                provider=(source or cfg.get("jobs_provider", "auto")),
                country=cfg.get("search_country", "") or "",
                monthly_limit=_month_limit,
            )
        except Exception as e:  # noqa: BLE001 — surface the reason to the user, don't crash the turn
            return f"Job search failed: {e}"
        # Say who answered. A keyless board is one slice of the market, not a search of all of it —
        # the user must be able to tell the two apart.
        src = f"Source: {result.provider_label}"
        if result.keyed_quotas:
            # One count per request a JSearch vendor answered (RapidAPI or OpenWeb Ninja, alone or
            # in a list). A vendor that reports no allowance is noted first, so its empty answer
            # doesn't erase the allowance another vendor reported in the same search.
            for _quota in sorted(result.keyed_quotas, key=bool):
                _wl.note_jsearch_call(_quota)
            if result.quota.get("limit"):
                src += f" ({result.quota['remaining']} of {result.quota['limit']} requests left on the key's plan)"
        # Every keyed source that answered: what is left of its month (search_jobs counted the call).
        for _keyed in [p for p in (result.providers or [result.provider]) if p in jobsource.JSEARCH_VENDORS]:
            if _keyed == "jsearch" and result.quota.get("limit"):
                continue  # RapidAPI reported its own allowance: said above
            _month = _wl.month_usage(_keyed, _month_limit)
            _name = jobsource._JOB_API_LABELS[_keyed]
            if _month["limit"]:
                src += (
                    f" ({_name}: {_month['left']} of {_month['limit']} requests left this month, "
                    f"refills {_month['refill']})"
                )
            else:
                src += f" ({_name}: {_month['used']} request(s) sent this month, no monthly limit set)"
        if result.fallback_reason:
            src += (
                " — A keyed source didn't answer; keyless sources provide fallback results. "
                + result.fallback_reason.rstrip(".")
            )
        elif result.keyless_fallback:
            src += (
                " — keyless (no Job-source API key set), remote roles only; add a JSearch key in "
                "Settings → Career Coach for Google-for-Jobs coverage"
            )
        if result.provider in jobsource.KEYLESS:
            src += f". {result.matched} of the {result.fetched} posting(s) it returned mention the query"
            if location:
                src += f"; {result.provider_label.split(' (')[0]} ignores `location`"
        elif keyless_answered := [p for p in result.providers if p in jobsource.KEYLESS]:
            # A list or "all": the same disclosure, over everything the sources sent together.
            src += (
                f". {result.matched} of the {result.fetched} posting(s) they returned are left after keeping "
                "the keyless boards' postings that mention the query and merging duplicates"
            )
            if location:
                names = ", ".join(jobsource.PROVIDER_LABELS[p].split(" (")[0] for p in keyless_answered)
                src += f"; {names} ignore{'s' if len(keyless_answered) == 1 else ''} `location`"
        src += "."
        for failed, reason in result.failures.items():
            src += f" {jobsource.PROVIDER_LABELS[failed]} failed: {reason}"
        from .search import boards, scan, watchlist
        from .record import state

        # List what can reach the inbox, so the count the agent reports is the count the operator sees.
        # never shown, never counted: a blocked site's link, and a lead only a blocked site carries
        # (the background watch traces those to the company's own posting; a chat search doesn't)
        listed = [j for j in result.jobs if not boards.blocked_site(j.get("url", "")) and not j.get("via_blocked")]
        jobs = [j for j in listed if boards.passes(j, locations=location)]
        left_out = len(listed) - len(jobs)
        if left_out:
            src += f" Left out {left_out} other(s) outside your locations."
        try:
            index = scan.tracked_index(state.load_applications())
            matches = [
                {
                    **j,
                    "id": f"{j['source']}:{j['url']}",
                    "hash": boards.content_hash(j["title"], j.get("snippet", ""), j.get("location", "")),
                }
                for j in jobs
            ]
            from .search import fitscore

            fitscore.rate_all(matches, query, fitscore.min_salary(cfg))
            untracked = [j for j in matches if not scan.annotate(j, index)["tracked"]]
            watchlist.add_to_inbox(untracked)
            # Retain displayed results for the view without repeating them in the digest.
            watchlist.drop_from_inbox([j["id"] for j in untracked])
        except state.StoreUnreadable as exc:
            src += f" Results could not reach the inbox: {exc}."
        if not jobs:
            return f"No postings found for {query!r}. Try a broader query or a different location.\n{src}"
        from .search.boards import age_days

        def _line(i: int, j: dict) -> str:
            age = age_days(j.get("posted", ""))
            extra = [f"posted {int(age)}d ago"] if age is not None else []
            if j.get("comp"):
                extra.append(j["comp"])
            tail = f" · {' · '.join(extra)}" if extra else ""
            return f"{i}. {j['title']} — {j['company']} · {j['location'] or 'n/a'}{tail} ({j['source']})\n   {j['url']}"

        lines = [_line(i, j) for i, j in enumerate(jobs, 1)]
        return (
            f"Found {len(jobs)} role(s):\n"
            + "\n".join(lines)
            + f"\n\n{src}\nWant me to evaluate fit or track any of these?"
        )

    if extended:  # legacy name behind extended_tools; find_roles(source="market") is the default path
        registry.register_tool(careercoach_search_jobs)
    return careercoach_search_jobs


# ── agent tool: find roles (the default entry point — watchlist boards or the live market) ─
# S4b merges careercoach_scan_boards + careercoach_search_jobs behind one lean tool. It REUSES both
# code paths as-is (dispatching to the tool objects the two registrars built), so no behaviour moves
# and the S1a inbox feed the board scan writes is kept.
def _register_find_roles_tool(registry, scan_boards, search_jobs) -> None:
    @tool
    async def careercoach_find_roles(
        source: str = "watched",
        query: str = "",
        roles: str = "",
        locations: str = "",
        max_age_days: int = -1,
        only_new: bool = False,
        limit: int = 0,
        remote: bool = False,
        provider: str = "",
    ) -> str:
        """Find roles to pursue. source="watched" (default) scans the companies on your watchlist's own
        job boards — the freshest source, and it feeds the pipeline inbox; source="market" searches live
        postings across the job source. Both sources retain results in the view inbox, marked as
        already shown so the digest does not repeat them. `roles`/`query` are the titles or keywords to match (both
        accepted); `locations` where (places, or "remote"); `max_age_days` 0 = any age; `only_new`
        (watched) shows only roles no earlier scan returned; `remote` (market) remote-only; `limit` caps
        results. `provider` (market) overrides Settings, accepting a single name, comma-separated names, or "all".
        Choose which companies are watched with careercoach_watchlist."""
        src = (source or "watched").strip().lower()
        if src == "market":
            from .search.hunt import filters
            from .record.profile import StoreUnreadable

            try:
                defaults = filters(registry.config)
            except StoreUnreadable as exc:
                return f"Cannot read scan defaults: {exc}"
            q = (query or roles or defaults["roles"]).strip()
            locations = locations or defaults["locations"]
            if not q:
                return "What should I search the market for? Pass a role title or keywords as `query`."
            # A comma list (the target roles, by default) is several searches, not one query: sent whole,
            # 28 roles made one unmatchable query, and HN's search answered it with a 400.
            # Only the defaulted target-role list fans out; a caller's own query is searched as given.
            many = [r.strip() for r in q.split(",") if r.strip()] if not (query or roles) else [q]
            if len(many) <= 1:
                return await search_jobs.ainvoke(
                    {"query": q, "location": locations, "remote": remote, "limit": limit or 10, "source": provider}
                )
            picked = many[:MARKET_ROLE_CAP]
            parts = []
            for role in picked:
                out = await search_jobs.ainvoke(
                    {"query": role, "location": locations, "remote": remote, "limit": limit or 5, "source": provider}
                )
                parts.append(f"## {role}\n{out}")
            if len(many) > len(picked):
                parts.append(f"(Searched the first {len(picked)} of {len(many)} roles; pass `query` to search others.)")
            return "\n\n".join(parts)
        if src in ("watched", ""):
            return await scan_boards.ainvoke(
                {
                    "companies": "",
                    "roles": roles or query,
                    "locations": locations,
                    "max_age_days": max_age_days,
                    "only_new": only_new,
                    "limit": limit or 40,
                }
            )
        return f'Unknown source {source!r} — use "watched" (your watchlist\'s boards) or "market" (a live search).'

    registry.register_tool(careercoach_find_roles)


def _register_hunt_tools(registry, cfg, extended: bool):
    from .search.hunt import register_hunt_tools

    return register_hunt_tools(registry, cfg, extended)


# ── agent tool: the search + watch settings (get / set the config keys the scan reads) ────────────
# A read-and-WRITE surface for the handful of search/watch config keys an operator would otherwise
# have to open Settings ▸ Career Coach to change. The allowlist is exactly the keys the board scan and
# the background watch read (hunt.filters + _register_job_watch); anything NOT on it — the jobs_api_key
# secret, the document/workspace knobs, an unknown key — is refused and never echoed. A set applies to
# live config and the snapshot captured by scan tools, and persists through the host's plugin-config
# store (ADR 0019) so it survives a restart. YAML is never hand-edited.
_SETTINGS_STR_KEYS = ("target_roles", "title_exclude", "locations", "search_country", "source_controls")
_SETTINGS_INT_KEYS = (
    "max_age_days",
    "watch_interval_min",
    "watch_min_score",
    "watch_market_queries",
    "jobs_api_monthly_limit",
    "followup_days",
    "min_salary",
)
_SETTINGS_BOOL_KEYS = ("watch_enabled",)
_SETTINGS_KEYS = _SETTINGS_STR_KEYS + _SETTINGS_INT_KEYS + _SETTINGS_BOOL_KEYS
_SECRET_KEYS = frozenset({"jobs_api_key"})  # mirrors the manifest `secrets:` — refused, never read back
# Manifest defaults, so `get` shows the effective value for a key the operator never set.
_SETTINGS_DEFAULTS = {
    "target_roles": "",
    "title_exclude": "intern, internship, new grad",
    "locations": "",
    "search_country": "",
    "source_controls": "",
    "max_age_days": 30,
    "watch_interval_min": 180,
    "watch_min_score": 65,
    "watch_market_queries": 3,
    "jobs_api_monthly_limit": 200,
    "followup_days": 10,
    "min_salary": 0,
    "watch_enabled": False,
}
# Sensible bounds for the number keys, matching the manifest/usage (watch_interval_min floors at 5,
# watch_min_score is a 0-100 score). Type validation is the hard requirement; these keep a stored
# value in range the way the Settings surface would.
_SETTINGS_INT_BOUNDS = {
    "max_age_days": (0, None, "0 or more (0 = any age)"),
    "watch_interval_min": (5, None, "at least 5 (minutes)"),
    "watch_min_score": (0, 100, "between 0 and 100"),
    "watch_market_queries": (1, 10, "between 1 and 10 (keyed requests per pass)"),
    "jobs_api_monthly_limit": (0, None, "0 or more (requests a month per keyed source, 0 = no limit)"),
    "followup_days": (1, None, "at least 1 (days)"),
    "min_salary": (0, None, "0 or more (annual, 0 = no pay floor)"),
}


def _live_cfg(registry) -> dict:
    """The freshest plugin config: the host re-reads its store via ``live_config()``; with no host that
    falls back to the register-time snapshot (``registry.config``), which is the same dict a set mutates."""
    live = getattr(registry, "live_config", None)
    if callable(live):
        try:
            cfg = live()
            if isinstance(cfg, dict):
                return cfg
        except Exception:  # noqa: BLE001 — a flaky host read must not break a read-only tool
            pass
    cfg = getattr(registry, "config", None)
    return cfg if isinstance(cfg, dict) else {}


def _live_target_roles(registry) -> str:
    """The operator's current target roles, resolved the way the search resolves them
    (``hunt.filters``: the setting, else the confirmed profile's). An unreadable profile falls back
    to the setting alone; "" when there are none (then nothing is marked stale)."""
    from .record.profile import StoreUnreadable
    from .search.hunt import filters

    cfg = _live_cfg(registry)
    try:
        return filters(cfg)["roles"] or ""
    except StoreUnreadable:
        return cfg.get("target_roles", "") or ""


def _fmt_setting_value(value) -> str:
    """How a setting reads back to the operator: booleans as true/false, a blank as ``(blank)``."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None or value == "":
        return "(blank)"
    return str(value)


def _show_setting(cfg, key: str) -> str:
    """The display value for one key — normalized to its type so a value stored as a string
    (``"30"``, ``"true"``) still reads back as a number/bool."""
    raw = cfg.get(key, _SETTINGS_DEFAULTS.get(key))
    if key in _SETTINGS_BOOL_KEYS:
        return _fmt_setting_value(_as_bool(raw))
    if key in _SETTINGS_INT_KEYS:
        try:
            return _fmt_setting_value(int(str(raw).strip()))
        except (TypeError, ValueError):
            return _fmt_setting_value(raw)
    return _fmt_setting_value(raw)


def _refuse_setting(key: str) -> str:
    """A clear refusal for a key careercoach_settings won't touch — a secret or anything off the
    allowlist. The value is never read or echoed."""
    if key in _SECRET_KEYS:
        return (
            f"{key} is a secret and can't be read or changed here — set it in Settings ▸ Career Coach "
            "(it's stored in secrets.yaml and never shown). Nothing changed."
        )
    return (
        "That key isn't a Career Coach search/watch setting this tool can change. "
        f"Changeable keys: {', '.join(_SETTINGS_KEYS)}. Other settings (and the job-source API key) "
        "live in Settings ▸ Career Coach. Nothing changed."
    )


def _coerce_setting(key: str, raw: str):
    """Parse + validate ``raw`` for one allowlisted key. Returns ``(value, None)`` on success, or
    ``(None, message)`` with a ready-to-return refusal. Number keys reject non-numeric input and
    out-of-range values; the bool key accepts only the usual truthy/falsey words."""
    text = (raw or "").strip()
    if key == "source_controls":
        from .search.sweep import parse_source_controls

        try:
            parse_source_controls(text)  # validate only; the text is stored as the operator wrote it
        except ValueError as exc:
            return None, str(exc)
        return text, None
    if key in _SETTINGS_STR_KEYS:
        return text, None  # strings pass through (trimmed); "" validly clears a key
    if key in _SETTINGS_BOOL_KEYS:
        low = text.lower()
        if low in ("1", "true", "yes", "on"):
            return True, None
        if low in ("0", "false", "no", "off"):
            return False, None
        return None, f"{key} is a true/false setting — pass true or false, not {raw!r}."
    if key in _SETTINGS_INT_KEYS:
        try:
            number = int(text)
        except (TypeError, ValueError):
            return None, f"{key} is a number — pass a whole number, not {raw!r}."
        lo, hi, desc = _SETTINGS_INT_BOUNDS.get(key, (None, None, ""))
        if (lo is not None and number < lo) or (hi is not None and number > hi):
            return None, f"{key} must be {desc}; got {number}."
        return number, None
    return None, _refuse_setting(key)  # unreachable for an allowlisted key


def _config_write_succeeded(result) -> bool:
    """Honor the host's ConfigSetResult.ok and older registry writer responses."""
    if isinstance(result, dict):
        return bool(result.get("ok", True)) and not result.get("error")
    return result is not False and bool(getattr(result, "ok", True))


async def _write_plugin_config(registry, key: str, value) -> bool:
    """Persist ONE config key to the host's durable plugin-config store (ADR 0019) — the same write path
    Settings ▸ Career Coach uses — so the value survives a restart. Lazy + guarded like every other host
    seam here: returns True if a host store accepted the write, False when no host is present (the
    host-free suite, which monkeypatches this seam). Never hand-edits YAML."""
    from inspect import isawaitable

    section = getattr(registry, "config_section", None) or getattr(registry, "plugin_id", "") or "careercoach"
    # Forward-compatible: use a registry-level writer if the host grows one (the write pair to
    # live_config()); most hosts expose the config store as a module function instead (below).
    writer = getattr(registry, "set_config", None)
    if callable(writer):
        try:
            result = writer(key, value)
            if isawaitable(result):
                result = await result
            if _config_write_succeeded(result):
                return True
        except Exception as exc:  # noqa: BLE001 — fall through to the module path
            log.warning("[careercoach] registry.set_config(%s) failed: %s", key, exc)
    try:
        from ops.config import set_config  # the host's plugin-config writer (src/ops/config.py)
    except Exception:  # noqa: BLE001 — no host, or a host without this module
        return False
    try:
        # The disk writer merges top-level YAML sections; plugin_config is only a runtime field.
        result = await set_config({section: {key: value}})
        return _config_write_succeeded(result)
    except Exception as exc:  # noqa: BLE001 — report session-only persistence to the caller
        log.warning("[careercoach] durable config write for %s failed: %s", key, exc)
        return False


def _register_settings_tool(registry) -> None:
    @tool
    async def careercoach_settings(action: str = "get", key: str = "", value: str = "") -> str:
        """Read or change the Career Coach search + background-watch settings — the keys that decide which
        roles the board scan and the daily watch surface. action="get" (default): with no `key`, list every
        changeable key and its current value; with a `key`, show just that one. action="set": write `key` to
        `value` and report the old → new change — it takes effect on the next scan (no restart) and is saved
        for later. Changeable keys: target_roles, title_exclude, locations, search_country, max_age_days,
        watch_enabled, watch_interval_min, watch_min_score, followup_days, source_controls (per-source
        market limits, e.g. "himalayas:cap=40:min=80, remoteok:off"). The job-source API key and every
        other setting are off-limits here — change those in Settings ▸ Career Coach."""
        act = (action or "get").strip().lower()
        k = (key or "").strip()
        if act == "get":
            cfg = _live_cfg(registry)
            if not k:
                lines = [f"- {name}: {_show_setting(cfg, name)}" for name in _SETTINGS_KEYS]
                return 'Career Coach search + watch settings (change one with action="set"):\n' + "\n".join(lines)
            if k not in _SETTINGS_KEYS:
                return _refuse_setting(k)
            return f"{k}: {_show_setting(cfg, k)}"
        if act == "set":
            if not k:
                return (
                    'To change a setting, pass its key and value, e.g. action="set", key="max_age_days", '
                    'value="14". Call action="get" to list the changeable keys.'
                )
            if k not in _SETTINGS_KEYS:  # a secret or unknown key — refused before any value is read
                return _refuse_setting(k)
            new_value, err = _coerce_setting(k, value)
            if err:
                return f"Not changed: {err}"
            cfg = _live_cfg(registry)
            old_value = cfg.get(k, _SETTINGS_DEFAULTS.get(k))
            saved = await _write_plugin_config(registry, k, new_value)
            # Persistence may replace the live mapping. Refresh it and the snapshot captured by
            # existing tools, also when only a session-local update is available.
            try:
                _live_cfg(registry)[k] = new_value
                registry.config[k] = new_value
            except Exception:  # noqa: BLE001 — a tool never raises
                return "The config write completed, but the in-process config couldn't be refreshed."
            tail = (
                ""
                if saved
                else " (applied for this session; the host didn't confirm a durable save, so it may not "
                "survive a restart — set it in Settings ▸ Career Coach to make it stick)"
            )
            return f"Set {k}: {_fmt_setting_value(old_value)} → {_fmt_setting_value(new_value)}.{tail}"
        return f'Unknown action {action!r} — use "get" or "set".'

    registry.register_tool(careercoach_settings)


def _import_detail(row: dict) -> str:
    """One line saying what an import row would do — the numbers come from the same plan that
    writes, so the preview can't promise one thing and write another."""
    if row["outcome"] == "kept":
        return f"file says {row['file']!r}, profile keeps {row['old']!r}"
    if row["error"] is not None:
        return str(row["error"]).split("\n", 1)[0]
    if row["outcome"] == "unchanged":
        return ""
    if row["field"] in ("name", "location", "work_auth", "contact", "headlines"):
        return f"{row['new']!r}" + (f" (was {row['old']!r})" if row["old"] else "")
    return f"{len(row['added'])} new line(s)" + (f", {len(row['dropped'])} removed" if row["dropped"] else "")


# ── the role-packet workspace: scaffold + write + assemble (the gated resume flow) ─
# Deterministic file mechanics for the `role-packet` skill — create the folder-per-role tree,
# write named artifacts into it, assemble the deliverable, and seed the workspace from the
# fill-in templates/. Pure logic lives in applying/packet.py (host-free, tested); these tools are the
# thin agent surface. The *content* of each artifact is the agent's job (driven by the skill).
def _register_packet_tools(registry, cfg, extended: bool):
    from functools import wraps
    from pathlib import Path

    from .applying import packet, resume
    from .record import profile

    templates_dir = Path(__file__).resolve().parent / "templates"

    def _root() -> str:
        return cfg.get("packet_root", "") or ""

    def _with_workspace_notice(fn):
        @wraps(fn)
        def wrapped(*args, **kwargs):
            result = fn(*args, **kwargs)
            notice = packet.legacy_workspace_notice(_root())
            return f"{result}\n\nWorkspace upgrade notice: {notice}" if notice else result

        return wrapped

    @tool
    @_with_workspace_notice
    def careercoach_init_workspace() -> str:
        """Seed the job-search workspace with the fill-in templates (Experience.md, story bank, reviewer rules, humanize,
        improvements log). Only adds missing files, never overwrites. Run once before the first role packet."""
        root = packet.resolve_root(_root())
        res = packet.init_workspace(root, templates_dir)
        if not res["created"]:
            return f"Workspace at {res['root']} already seeded ({len(res['skipped'])} file(s) left untouched)."
        made = "\n".join(f"  - {r}" for r in res["created"])
        return (
            f"Seeded your workspace at {res['root']}:\n{made}\n\n"
            "Next: build the operator profile with /setup-coach — it's the record everything the "
            "coach writes is anchored to. If they'd rather write their history into "
            "Resume/Experience.md, bring it in afterwards with careercoach_import_experience."
        )

    @tool
    def careercoach_get_profile(field: str = "", variant: str = "") -> str:
        """Read the operator's verified profile. No `field`: the completeness index (same as the <operator_profile>
        block). With `field` (roles, education, skills, do_not_claim, stories, notes, name, location, work_auth,
        contact, headlines, resume): that section in full — read it before drafting from it.
        For field="resume", `variant` selects a saved tailored body; empty reads the master."""
        prof, err = profile.load_profile_checked()
        if err:
            return profile.unreadable_block(err)
        field = (field or "").strip()
        if variant:
            if field != "resume":
                return "variant is only supported for field='resume'."
            try:
                prof = profile.select_resume(prof, variant)
            except ValueError as e:
                return str(e)
        if not field:
            cov = profile.completeness(prof)
            if cov["empty"]:
                return (
                    "No operator profile recorded yet. Run /setup-coach to build one — and "
                    "harvest what already exists (memory, artifacts, any CV in the workspace) "
                    "before asking the operator anything."
                )
            return (
                f"Profile: {cov['filled']} of {cov['total']} fields"
                + (f" (updated {cov['updated']})" if cov["updated"] else "")
                + f"\n  known:   {', '.join(cov['known'])}"
                + f"\n  missing: {', '.join(cov['missing']) or 'nothing'}"
            )
        if field in profile.IDENTITY_FIELDS:
            return prof["identity"].get(field) or f"{field} is not recorded yet."
        if field in profile.SECTIONS:
            return prof["sections"].get(field) or f"{field} is not recorded yet."
        known = ", ".join(list(profile.IDENTITY_FIELDS) + list(profile.SECTIONS))
        return f"unknown profile field {field!r}; known: {known}"

    @tool
    def careercoach_update_profile(
        field: str, content: str, mode: str = "append", confirm_removal: bool = False, variant: str = ""
    ) -> str:
        """Record one profile field the operator told you or confirmed — never anything else; this profile is the
        anti-fabrication anchor for every CV, letter and answer. `field`: identity (name, location, work_auth,
        contact, headlines — pass the whole value) or section (roles, education, skills, do_not_claim, stories, notes
        — appends). To correct, read it with careercoach_get_profile and write the whole section back with
        mode="replace". Dropping or rewording a do_not_claim line needs confirm_removal=true, only when the operator
        explicitly asked. For field="resume", `variant` is a lowercase hyphen-separated slug for an
        operator-approved tailored body stored alongside the master; empty variant updates the master.
        To correct a variant, pass the same variant to careercoach_get_profile and this tool."""
        try:
            saved = profile.update_field(field, content, mode=mode, confirm_removal=confirm_removal, variant=variant)
        except (KeyError, ValueError, PermissionError, profile.StoreUnreadable) as e:
            return str(e.args[0]) if isinstance(e, KeyError) and e.args else str(e)
        if variant:
            field = f"resume variant {variant!r}"
        cov = profile.completeness(saved)
        coverage = f"Profile now {cov['filled']}/{cov['total']} fields" + (
            f"; still missing: {', '.join(cov['missing'])}" if cov["missing"] else " — complete."
        )
        change = saved.get("change")
        if change == "unchanged":
            if not (content or "").strip() and mode == "append":
                return f"Nothing recorded: content was empty (sections append; to clear one, use mode='replace'). {coverage}"
            return f"{field} already holds that — nothing changed. {coverage}"
        verb = {"appended": "Added to", "replaced": "Replaced"}.get(change, "Recorded")
        return f"{verb} {field}. {coverage}"

    @tool
    def careercoach_export_experience() -> str:
        """Write a markdown snapshot of the profile to `Resume/Experience (profile export).md`, regenerated each run.
        Never touches the operator's own Resume/Experience.md."""
        prof, err = profile.load_profile_checked()
        if err:
            return f"Not exported: {profile.unreadable_block(err)}"
        if profile.completeness(prof)["empty"]:
            return "Nothing to export yet — no operator profile has been recorded."
        root = packet.resolve_root(_root())
        res = packet.write_export(root, profile.to_markdown(prof))
        return f"Exported the profile → {res['path']} (their own Resume/Experience.md is untouched)."

    @tool
    @_with_workspace_notice
    def careercoach_read_profile(doc: str = "experience") -> str:
        """Read the candidate's record or a workspace reference file — every CV bullet, evidence row and letter claim
        must trace to it. `doc`: experience (the live operator profile as markdown; Resume/Experience.md is never read
        here — see careercoach_import_experience), story-bank (STAR proof + do-NOT-claim guardrails), reviewer,
        humanize, improvements. Read `experience` before drafting in the candidate's name; if empty, build the profile
        — never invent."""
        root = packet.resolve_root(_root())
        if doc == "experience":
            prof, err = profile.load_profile_checked()
            if err:
                return profile.unreadable_block(err)
            if not profile.completeness(prof)["empty"]:
                return (
                    "The operator's career record — their operator profile, the single source of truth "
                    "(what careercoach_get_profile reads), rendered as markdown. Draft only from this; "
                    "record additions or corrections with careercoach_update_profile once they confirm.\n\n"
                    + profile.render_markdown(prof)
                )
            hint = ""
            res = packet.read_source(root, "experience", templates_dir)
            if res["exists"]:
                tpl = templates_dir / packet.SOURCES["experience"]
                fields, _, _ = profile.parse_experience(
                    res["text"], tpl.read_text(encoding="utf-8") if tpl.is_file() else ""
                )
                if fields:
                    hint = (
                        f" Their own {res['path']} has history in it that isn't in the profile: offer to "
                        "bring it in with careercoach_import_experience (preview first, apply once they confirm)."
                    )
            return (
                "No operator profile recorded yet, so there is no career record to draft from — do NOT "
                "invent one. Run /setup-coach (or interview them) and record it with "
                "careercoach_update_profile." + hint
            )
        try:
            res = packet.read_source(root, doc, templates_dir)
        except KeyError as e:
            return f"{e}"
        if not res["exists"]:
            return (
                f"{doc} not found at {res['path']} — the workspace isn't seeded yet. "
                "Run careercoach_init_workspace first."
            )
        if doc in packet.WRITABLE_SOURCES and not res["edited"]:
            return (
                f"{doc} at {res['path']} is still the untouched template — the candidate hasn't "
                "filled it in. Do NOT draft from its placeholder text; ask them (or run /setup-coach) "
                "and save what they confirm with careercoach_write_profile.\n\n"
                f"{res['text']}"
            )
        return res["text"]

    @tool
    @_with_workspace_notice
    def careercoach_import_experience(
        apply: bool = False, preview_id: str = "", mode: str = "append", confirm_removal: bool = False
    ) -> str:
        """Import the operator's own Resume/Experience.md into the profile (the only way its content reaches you). Call
        without `apply` first: writes nothing, returns a per-field preview and a `preview_id` — show it to the
        operator. Only after they confirm, call with apply=true and that preview_id (refused if the file, profile,
        mode or confirm_removal changed). mode="append" merges missing lines; "replace" makes sections match the file.
        Dropping a do_not_claim line needs confirm_removal=true on their explicit say-so."""
        root = packet.resolve_root(_root())
        res = packet.read_source(root, "experience", templates_dir)
        if not res["exists"]:
            return f"No Resume/Experience.md at {res['path']} — nothing to import."
        tpl = templates_dir / packet.SOURCES["experience"]
        fields, unmapped, notes = profile.parse_experience(
            res["text"], tpl.read_text(encoding="utf-8") if tpl.is_file() else ""
        )
        if not fields and not unmapped:
            return f"{res['path']} is still the untouched template — nothing to import."
        source = hashlib.sha256(res["text"].encode("utf-8")).hexdigest()
        pid = ""
        try:
            if apply:
                if not preview_id:
                    return (
                        "Not imported: an apply needs the preview_id from a preview the operator has seen. "
                        "Call this without apply, show them what it would change, and pass the preview_id it gives."
                    )
                rows = profile.apply_import(
                    fields, preview_id=preview_id, mode=mode, confirm_removal=confirm_removal, source=source
                )
            else:
                rows, pid = profile.plan_import(fields, mode=mode, confirm_removal=confirm_removal, source=source)
        except (ValueError, PermissionError, profile.StoreUnreadable) as e:
            return f"Not imported: {e}"

        head = "Imported" if apply else "Import preview — nothing written yet"
        lines = [f"{head} (mode={mode}) from {res['path']}:"]
        for r in rows:
            lines.append(f"  {r['field']}: {r['outcome']}" + (f" — {_import_detail(r)}" if _import_detail(r) else ""))
            lines += [f"      + {ln.strip()[:160]}" for ln in r["added"][:8]]
            lines += [f"      - {ln[:160]}" for ln in r["dropped"][:8]] if r["outcome"] == "replaced" else []
            if len(r["added"]) > 8 or (r["outcome"] == "replaced" and len(r["dropped"]) > 8):
                lines.append("      …")
        if not rows:
            lines.append("  (nothing in it maps to a profile field)")
        lines += [f"  note: {n}" for n in dict.fromkeys(notes)]
        outcomes = {r["outcome"] for r in rows}
        if "kept" in outcomes:
            lines.append("'kept' = the file differs from the profile; mode='replace' takes the file's version.")
        if unmapped:
            lines.append(
                f"Not imported — {len(unmapped)} line(s) match no profile field; raise them with the operator "
                "and record what they confirm with careercoach_update_profile:"
            )
            lines += [f"  {u[:160]}" for u in unmapped[:12]] + (["  …"] if len(unmapped) > 12 else [])
        if outcomes == {"unchanged"}:
            lines.append("Nothing new to import: the profile already has everything the file says.")
        elif not apply and outcomes & {"set", "appended", "replaced"}:
            lines.append(
                f"Show the operator this preview; if they confirm, call again with apply=true, preview_id={pid!r}."
            )
        if apply:
            cov = profile.completeness()
            lines.append(f"Profile now {cov['filled']}/{cov['total']} fields.")
        return "\n".join(lines)

    @tool
    def careercoach_write_profile(doc: str, content: str) -> str:
        """Save the story bank (doc="story-bank") after the candidate confirmed it — never write a claim they didn't give
        you. Overwrites the whole file: read it first (careercoach_read_profile) and pass the full merged markdown.
        Career history goes to careercoach_update_profile, not here."""
        if doc == "experience":
            return (
                "Not written: Resume/Experience.md is the operator's own file, and their history lives in "
                "the operator profile, the single source of truth. Record what they confirmed with "
                "careercoach_update_profile (mode='replace' to correct a section you've read in full). "
                "If THEY edited Experience.md, bring it in with careercoach_import_experience."
            )
        root = packet.resolve_root(_root())
        try:
            res = packet.write_source(root, doc, content)
        except (KeyError, PermissionError) as e:
            return f"{e}"
        return f"{'Updated' if res['replaced'] else 'Wrote'} {doc} → {res['path']}"

    @tool
    def careercoach_scaffold_role(company: str, role: str, req: str = "", raw_jd: str = "") -> str:
        """Start a role packet (Phase 1, Intake): create Companies/<company>/Roles/<role - req>/ with the posting
        (`raw_jd`) and a process log. `req` is an optional requisition id. Idempotent. Then write each gated artifact
        with careercoach_write_artifact (role-packet skill)."""
        root = packet.resolve_root(_root())
        out = packet.scaffold_role(root, company, role, req, raw_jd=raw_jd)
        checklist = "\n".join(f"  - {packet.ARTIFACTS[k]}" for k in packet.AUTHORED)
        verb = "Reusing" if out["existed"] else "Created"
        return (
            f"{verb} role folder:\n  {out['path']}\n\n"
            "Artifacts to produce (one human-approved gate each — write with "
            "careercoach_write_artifact):\n"
            f"{checklist}\n\n"
            "Then run careercoach_assemble_packet to build 'role packet.md'."
        )

    @tool
    def careercoach_write_artifact(company: str, role: str, artifact: str, content: str, req: str = "") -> str:
        """Write one packet artifact (markdown `content`) into a role folder. `artifact`: recruiter-brief,
        hiring-manager-profile, evidence-map, tailored-resume, skills-entry, cover-letter, prompt-transcript. Only
        after the user approved that step."""
        root = packet.resolve_root(_root())
        try:
            res = packet.write_artifact(root, company, role, req, artifact, content)
        except KeyError as e:
            return f"{e}"
        return f"{'Updated' if res['replaced'] else 'Wrote'} {packet.ARTIFACTS[artifact]} → {res['path']}"

    @tool
    def careercoach_assemble_packet(company: str, role: str, req: str = "") -> str:
        """Phase 6 (QA): build 'role packet.md' from the produced artifacts, refresh the orchestration log, and report
        which sections are present or missing."""
        root = packet.resolve_root(_root())
        try:
            res = packet.assemble_packet(root, company, role, req)
        except FileNotFoundError as e:
            return f"{e}"
        present = ", ".join(res["present"]) or "none yet"
        missing = ", ".join(res["missing"]) or "none"
        try:
            registry.emit("documents_generated", {"company": company, "role": role, "sections": len(res["present"])})
        except Exception:  # noqa: BLE001 — the event bus is best-effort chrome
            pass
        return f"Assembled {res['path']}\n  present: {present}\n  missing: {missing}"

    @tool
    @_with_workspace_notice
    def careercoach_list_roles() -> str:
        """List role packets with artifact counts and each role folder's absolute path."""
        rows = packet.list_roles(packet.resolve_root(_root()))
        if not rows:
            return "No role packets yet. Start one with careercoach_scaffold_role(company, role)."
        return "\n".join(
            f"- {r['role']} @ {r['company']} — {r['artifacts']}/{r['total']} artifacts — {r['path']}" for r in rows
        )

    @tool
    def careercoach_render_resume(company: str = "", variant: str = "") -> str:
        """Render the operator's résumé to Resume/resume.html for an ATS upload. Prints ONLY the operator-approved
        `resume` profile section plus `name` and adds no claims; never reads the coaching record (roles, skills,
        notes, …), whose annotations must not reach an employer. Writes nothing and says why if the body is empty, has
        no `Contact:` line, or carries coach annotations — then draft a clean body, show the operator, and save it
        with careercoach_update_profile(field="resume", mode="replace") only after they approve. Returns the file://
        URL and the steps (browser_open → browser_pdf → browser_upload; the PDF must come from browser_pdf). Pass
        `company` to name the PDF. `variant` selects a saved slug (empty = master), writes
        Resume/resume-<variant>.html and defaults to resume-<variant>.pdf. Body format: apply-form skill."""
        prof, err = profile.load_profile_checked()
        if err:
            return f"Not rendered: {profile.unreadable_block(err)}"
        try:
            prof = profile.select_resume(prof, variant)
        except ValueError as e:
            return f"Not rendered — {e}"
        variant_arg = f', variant="{variant}"' if variant else ""
        missing = resume.missing_for_resume(prof)
        if missing:
            needs = []
            if "name" in missing:
                needs.append("a name")
            if "resume" in missing:
                needs.append("the operator-approved résumé body (the `resume` section)")
            if "contact" in missing:
                needs.append("a `Contact:` line in the résumé body (résumé Contact line)")
            return (
                f"Not rendered — a résumé needs {', and '.join(needs)}. Nothing was written. Draft a "
                "clean, employer-facing résumé body (a `Contact:` header line, optional `Headline:` / "
                "`Location:` lines, then `## ` sections), SHOW it to the operator, and save it with "
                f'careercoach_update_profile(field="resume", content=…, mode="replace"{variant_arg}) only AFTER they '
                "approve it. A résumé is never built from an unapproved body, and never from the "
                "coaching record — its notes are not for an employer."
            )
        annotations = resume.annotation_lines(prof)
        if annotations:
            quoted = "\n".join(f"  > {ln}" for ln in annotations)
            return (
                "Not rendered — the `resume` body carries coaching annotations that must never reach an "
                "employer. Nothing was written. The résumé body must hold only employer-facing text; "
                "these line(s) look like internal coaching notes:\n"
                f"{quoted}\n"
                "Rewrite the résumé body with the operator so it contains only what belongs on their "
                f'résumé, then save it with careercoach_update_profile(field="resume", …, mode="replace"{variant_arg}). '
                "It is never silently stripped — a stripped résumé could still misstate facts, so the "
                "operator-approved body is fixed instead."
            )
        root = packet.resolve_root(_root())
        path = resume.write_resume_html(root, prof, variant=variant)
        url = path.resolve().as_uri()
        pdf = resume.pdf_name(company or variant)
        return (
            f"Wrote the résumé HTML (built only from the operator-approved résumé body — no coaching "
            f"notes, no added claims) to:\n"
            f"  {path}\n\n"
            "Show the operator the rendered résumé and get their explicit approval before "
            "browser_upload — it has never been sent to an employer unreviewed.\n\n"
            "To turn it into a PDF an ATS form will accept, in this exact order:\n"
            f"  1. browser_open {url}\n"
            f'  2. browser_pdf("{pdf}")  — prints the open page into the browser plugin\'s capture '
            "folder; take the path from its 'Saved to' line\n"
            "  3. pass that path to browser_upload\n\n"
            "The PDF must come from browser_pdf: browser_upload only accepts files already in the "
            "browser's capture folder, and printing the opened file:// page is the only way one "
            "gets there."
        )

    @tool
    def careercoach_profile(
        action: str = "get",
        field: str = "",
        content: str = "",
        mode: str = "append",
        confirm_removal: bool = False,
        doc: str = "experience",
        apply: bool = False,
        preview_id: str = "",
        variant: str = "",
    ) -> str:
        """Read and maintain the operator's verified profile — the anti-fabrication anchor every CV,
        letter and answer traces to. action: "get" (the completeness index, or one `field`: roles,
        education, skills, do_not_claim, stories, notes, name, location, work_auth, contact, headlines, resume;
        `variant` selects a saved résumé for field="resume", empty = master);
        "read" (a `doc`: experience, story-bank, reviewer, humanize, improvements); "update" (record one
        `field` the operator confirmed — `content`, mode append/replace, confirm_removal to drop a
        do_not_claim line; `variant` selects a named résumé for field="resume", empty = master);
        "write" (save the story-bank `doc` with the full merged `content`);
        "import_experience" (import the operator's Resume/Experience.md — call without `apply` for a
        preview + preview_id, then apply=true with that id); "export_experience" (a markdown snapshot);
        "init_workspace" (seed the fill-in templates). Read before drafting; never invent. Defaults to
        "get"."""
        act = (action or "get").strip().lower()
        if act == "get":
            return careercoach_get_profile.invoke({"field": field, "variant": variant})
        if act == "read":
            return careercoach_read_profile.invoke({"doc": doc})
        if act == "update":
            return careercoach_update_profile.invoke(
                {
                    "field": field,
                    "content": content,
                    "mode": mode,
                    "confirm_removal": confirm_removal,
                    "variant": variant,
                }
            )
        if act == "write":
            return careercoach_write_profile.invoke({"doc": doc, "content": content})
        if act == "import_experience":
            return careercoach_import_experience.invoke(
                {"apply": apply, "preview_id": preview_id, "mode": mode, "confirm_removal": confirm_removal}
            )
        if act == "export_experience":
            return careercoach_export_experience.invoke({})
        if act == "init_workspace":
            return careercoach_init_workspace.invoke({})
        return (
            f"Unknown action {action!r} — use get, read, update, write, import_experience, "
            "export_experience or init_workspace."
        )

    @tool
    def careercoach_role_packet(
        action: str = "list",
        company: str = "",
        role: str = "",
        req: str = "",
        raw_jd: str = "",
        artifact: str = "",
        content: str = "",
    ) -> str:
        """The gated role-packet workspace (a folder per role). action: "scaffold" (start a packet —
        Companies/<company>/Roles/<role - req>/ with the posting `raw_jd` and a process log); "write"
        (write one `artifact`: recruiter-brief, hiring-manager-profile, evidence-map, tailored-resume,
        skills-entry, cover-letter, prompt-transcript — `content` markdown, only after the operator
        approved that step); "assemble" (build 'role packet.md' from the artifacts and report what's
        present/missing); "list" (role packets with artifact counts and paths). Defaults to "list"."""
        act = (action or "list").strip().lower()
        if act == "scaffold":
            return careercoach_scaffold_role.invoke({"company": company, "role": role, "req": req, "raw_jd": raw_jd})
        if act == "write":
            return careercoach_write_artifact.invoke(
                {"company": company, "role": role, "artifact": artifact, "content": content, "req": req}
            )
        if act == "assemble":
            return careercoach_assemble_packet.invoke({"company": company, "role": role, "req": req})
        if act == "list":
            return careercoach_list_roles.invoke({})
        return f"Unknown action {action!r} — use scaffold, write, assemble or list."

    # Default surface: the two merged façades + the unchanged résumé renderer.
    registry.register_tools([careercoach_profile, careercoach_role_packet, careercoach_render_resume])
    if extended:  # legacy names behind extended_tools — same implementations
        registry.register_tools(
            [
                careercoach_init_workspace,
                careercoach_get_profile,
                careercoach_update_profile,
                careercoach_export_experience,
                careercoach_import_experience,
                careercoach_read_profile,
                careercoach_write_profile,
                careercoach_scaffold_role,
                careercoach_write_artifact,
                careercoach_assemble_packet,
                careercoach_list_roles,
            ]
        )
    # Hand the two read-only profile readers to register() so the always-on delegate-read tool can
    # dispatch to them (the crew grounds on these even when extended is off — see below).
    return careercoach_get_profile, careercoach_read_profile


# ── agent tools: saved standard application answers (confirm once, reuse confirmed) ─
# The confirm-once ATS fields. Pure logic lives in record/answers.py (host-free, tested); these tools are
# the thin agent surface. Form filling draws ONLY from the confirmed set — an improvised answer is
# exactly the failure this replaces, so a draft is shown to the operator and confirmed before use.
def _unknown_answer_key(key: str) -> str:
    from .record import answers

    return f"Unknown answer key {key!r}. Valid keys: {', '.join(answers.STANDARD_KEYS)}."


def _register_answers_tools(registry, extended: bool):
    from .record import answers, profile

    @tool
    def careercoach_get_answers() -> str:
        """List the operator's standard application answers (email, phone, work authorization, sponsorship, LinkedIn,
        self-ID, pronouns): value, CONFIRMED or DRAFT, and missing keys. Only confirmed answers may fill a form. First
        use seeds drafts from the profile (self-ID: "Decline to self-identify"); the only answers it stores as confirmed
        are the name keys, from the operator's own profile name / Settings full_name."""
        try:
            stored, err = answers.load_checked()
            if err:
                # An unreadable file is reported, never seeded or written over — a seed now would
                # replace everything in it (see answers._load_strict).
                path = answers._path()
                out = [
                    f"Your saved standard answers file is unreadable ({err}): {path}",
                    "Nothing was changed, and nothing it holds can fill a form until it's fixed.",
                ]
                backup = profile.backup_path(path)
                if backup.is_file():
                    out.append(f"The version before the coach's last change is {backup}, if fixing the file is harder.")
                return "\n".join(out)
            # Seed the operator's starter answers (self-ID declines, the unambiguous contact pieces,
            # the location / work-auth drafts, and the name keys — CONFIRMED only when the profile and
            # the full_name setting agree) through the one seeding entry point every apply tool shares.
            # Run unconditionally, not only on an empty store: plan_fill / prepare may have already
            # seeded the names first, so an "if not stored" guard would skip the non-name drafts for
            # good. It's idempotent — never overwrites, demotes, or touches a confirmed entry.
            if _seed_answers(registry):
                stored, _ = answers.load_checked()
            lines = [
                "Standard application answers — ONLY confirmed values may fill a form; a draft must "
                "be shown to the operator and confirmed first.",
                "",
            ]
            missing: list[str] = []
            for key, desc in answers.STANDARD_KEYS.items():
                entry = stored.get(key)
                if entry and entry.get("value"):
                    tag = (
                        "confirmed" if entry.get("status") == answers.CONFIRMED else "DRAFT — not used until confirmed"
                    )
                    lines.append(f"  {key}: {entry['value']}  [{tag}] — {desc}")
                else:
                    missing.append(key)
            n = len(answers.confirmed())
            total = len(answers.STANDARD_KEYS)
            lines += ["", f"{n}/{total} confirmed."]
            if missing:
                lines.append("Missing (never recorded): " + ", ".join(missing))
            lines.append(
                "Propose a value with careercoach_propose_answer; after showing the operator the exact "
                "values and getting their explicit OK, confirm them with careercoach_confirm_answers."
            )
            return "\n".join(lines)
        except Exception as e:  # noqa: BLE001 — a tool never raises
            return f"Could not read your standard answers: {e}"

    @tool
    def careercoach_propose_answer(key: str, value: str) -> str:
        """Save a DRAFT value for one standard answer key (e.g. phone_number, authorized_us). Drafts never fill a form
        until careercoach_confirm_answers; changing a confirmed value sends it back to draft."""
        key = (key or "").strip()
        try:
            answers.propose(key, value)
        except KeyError:
            return _unknown_answer_key(key)
        except Exception as e:  # noqa: BLE001 — a tool never raises
            return f"Not saved: {e}"
        return (
            f"Saved {key} as a draft: {(value or '').strip()!r}. It will NOT be used to fill a form "
            "until the operator confirms it with careercoach_confirm_answers."
        )

    @tool
    def careercoach_confirm_answers(keys: str) -> str:
        """Promote drafts to CONFIRMED (`keys` comma-separated). Call ONLY after showing the operator the exact values
        and getting their explicit confirmation in this conversation — never on their behalf."""
        requested = [k.strip() for k in (keys or "").split(",") if k.strip()]
        if not requested:
            return "No keys given. Pass a comma-separated list of the keys the operator confirmed."
        unknown = [k for k in requested if k not in answers.STANDARD_KEYS]
        if unknown:
            return _unknown_answer_key(", ".join(unknown))
        try:
            promoted = answers.confirm(requested)
        except Exception as e:  # noqa: BLE001 — a tool never raises
            return f"Not confirmed: {e}"
        skipped = [k for k in requested if k not in promoted]
        out: list[str] = []
        if promoted:
            out.append("Confirmed: " + ", ".join(promoted) + ". These may now be used to fill a form.")
        if skipped:
            out.append(
                "Nothing to confirm for: "
                + ", ".join(skipped)
                + " — no value is stored yet; propose one first with careercoach_propose_answer."
            )
        return "\n".join(out) or "Nothing confirmed."

    @tool
    def careercoach_answers(action: str = "get", key: str = "", value: str = "", keys: str = "") -> str:
        """The operator's standard application answers (email, phone, work authorization, sponsorship,
        LinkedIn, self-ID, pronouns). action: "get" (list each value with CONFIRMED/DRAFT status plus
        the missing keys; first use seeds drafts from the profile); "propose" (save a DRAFT `value` for
        one `key`); "confirm" (promote drafts to CONFIRMED — `keys` comma-separated — only after showing
        the operator the exact values and getting their explicit OK). Only confirmed answers may fill a
        form. Defaults to "get"."""
        act = (action or "get").strip().lower()
        if act == "get":
            return careercoach_get_answers.invoke({})
        if act == "propose":
            return careercoach_propose_answer.invoke({"key": key, "value": value})
        if act == "confirm":
            return careercoach_confirm_answers.invoke({"keys": keys})
        return f"Unknown action {action!r} — use get, propose or confirm."

    registry.register_tool(careercoach_answers)
    if extended:  # legacy names behind extended_tools — same implementations
        registry.register_tools([careercoach_get_answers, careercoach_propose_answer, careercoach_confirm_answers])
    # The delegate-read tool reads the confirmed answers through this reader; hand it to register().
    return careercoach_get_answers


# ── a read-only grounding view for the delegate crew (ADR 0002) ───────────────────────────────
# The host builds subagents WITHOUT the plugin's profile middleware, so the always-on
# <operator_profile> block never reaches job_evaluator / application_writer. They must READ the
# verified profile (and the confirmed standard answers) to ground a score or a draft — but a
# hands-off workflow run has no operator to gate a write, so the crew must own NO tool that changes
# the record or confirms an answer in the operator's name (the anti-fabrication invariant). The
# merged careercoach_profile / careercoach_answers façades both carry write actions, so the crew is
# granted this instead: ONE always-on, read-only tool that dispatches to the very same read
# implementations and can never write. It lives on the default surface so the grant resolves with
# extended_tools off — the shipped config the crew actually runs in.
def _register_delegate_read_tool(registry, get_profile, read_profile, get_answers) -> None:
    @tool
    def careercoach_read_sources(
        source: str = "profile", doc: str = "experience", field: str = "", text: str = ""
    ) -> str:
        """Read-only view of the verified record a draft must trace to — for grounding before you
        score or write, never to change it. source="profile" (default): one `field` (roles, education,
        skills, do_not_claim, stories, notes, name, location, work_auth, contact, headlines) returns
        that section, or with no field the whole `doc` (experience, story-bank, reviewer, humanize,
        improvements) as markdown. source="answers": the operator's standard application answers with
        CONFIRMED/DRAFT status. source="check": pass a draft as `text` and get back every hard figure
        (percentages, money, multipliers, durations, numbers) in it that the operator's profile and
        story bank do NOT support — "Not found in your profile: …" for an invented value, "Check the
        direction: …" for one that's real but read the wrong way (a "cut by 70%" that became a "70%
        rate"), or "No unsupported figures." when the draft is clean. Guardrail sections are
        excluded as evidence; blank text requests a draft. Writes nothing — the operator
        records and confirms through the Career Coach view (careercoach_profile / careercoach_answers).
        Defaults to the experience profile."""
        src = (source or "profile").strip().lower()
        if src == "profile":
            if (field or "").strip():
                return get_profile.invoke({"field": field})
            return read_profile.invoke({"doc": doc})
        if src == "answers":
            return get_answers.invoke({})
        if src == "check":
            from .record import grounding

            if not (text or "").strip():
                return "No draft given. Pass the draft to check as text."

            # The same profile + story-bank the grounding readers serve — the figures a draft must
            # trace to. Read-only: this only reports, it never records anything.
            sources = "\n\n".join(
                grounding.supporting_text(read_profile.invoke({"doc": d})) for d in ("experience", "story-bank")
            )
            return grounding.render_flags(grounding.check_draft(text or "", sources))
        return f'Unknown source {source!r} — use "profile", "answers" or "check".'

    registry.register_tool(careercoach_read_sources)


# ── form filling: a PLAN before, a DIFF after (#4032 phase 3b) ────────────────
# The browser plugin reads a form (browser_form_read) and fills it (browser_fill/select/upload) —
# those tools are the AGENT's. Career Coach owns the deterministic halves: build a plan from the
# confirmed standard answers before filling, and diff the read-back against it after. Pure logic
# lives in applying/formfill.py (host-free, tested); these are the thin agent surface. A plan draws ONLY
# from confirmed answers plus the session's operator-supplied extras — an improvised answer is the
# failure this replaces, so an unmapped field is handed back for the operator, never guessed.
def _parse_form_json(form_json: str):
    """``(fields, error)``: the browser_form_read array, or a readable error. Accepts the array
    itself, or an object wrapping it under ``fields`` / ``form``, with or without the browser's
    content-boundary markers around it (``formfill.strip_page_boundaries``)."""
    import json as _json

    from .applying import formfill

    text = formfill.strip_page_boundaries(form_json or "").strip()
    if not text:
        return None, "No form JSON given. Pass the exact array that browser_form_read returned."
    try:
        data = _json.loads(text)
    except ValueError as e:
        return None, f"That form JSON could not be parsed ({e}). Pass the exact array browser_form_read returned."
    if isinstance(data, dict):
        for key in ("fields", "form"):
            if isinstance(data.get(key), list):
                data = data[key]
                break
    if not isinstance(data, list):
        return None, "That form JSON isn't a list of fields. browser_form_read returns one object per field."
    return data, ""


def _parse_extra_answers(extra_answers: str):
    """``(extra, error)``: the operator's one-off answers as a ``{label: value}`` dict, or a
    readable error. An empty string is an empty dict (no extras)."""
    import json as _json

    text = (extra_answers or "").strip()
    if not text:
        return {}, ""
    try:
        data = _json.loads(text)
    except ValueError as e:
        return (
            None,
            f'extra_answers could not be parsed ({e}). Pass a JSON object, e.g. {{"Start date": "Immediately"}}.',
        )
    if not isinstance(data, dict):
        return (
            None,
            'extra_answers must be a JSON object mapping a field label to a value, e.g. {"Start date": "Immediately"}.',
        )
    return {str(k): ("" if v is None else str(v)) for k, v in data.items()}, ""


def _resume_renderable() -> bool:
    """Whether a résumé can be rendered right now — the profile is readable and has everything
    ``careercoach_render_resume`` needs (name, contact, roles). Used to decide whether an Ashby
    required-résumé field becomes an upload row or is handed back to ask about."""
    from .record import profile
    from .applying import resume

    prof, err = profile.load_profile_checked()
    if err:
        return False
    return not resume.missing_for_resume(prof)


def _render_plan(plan: dict, company: str, role: str) -> str:
    from .applying import formfill

    rows = plan.get("rows", [])
    unmapped = plan.get("unmapped", [])
    unconfirmed = plan.get("unconfirmed", [])
    sid = plan.get("session_id", "")
    note = plan.get("note", "")

    who = " — ".join(x for x in (role.strip(), company.strip()) if x)
    out = [
        f"Fill plan ({who})" if who else "Fill plan",
        f"session_id: {sid}",
    ]
    if note:
        out += ["", f"⚠ {note}"]
    out += [
        "",
        "Fill IN THIS ORDER (values are from confirmed answers or the extra answers you supplied).",
        "Type, pick or tick NOTHING that isn't listed: verify blocks on any value outside this plan. When the",
        "operator answers a question, re-plan with their answer in extra_answers (keyed by the field's id or name).",
    ]
    if rows:
        for i, r in enumerate(rows, 1):
            action = r.get("action", "")
            target = r.get("target") or r.get("label", "")
            if action == formfill.SKIP:
                out.append(f"  {i}. [skip]   {target} — optional, no saved answer; leave blank")
                continue
            value = r.get("value", "")
            mark = "  [legal/eligibility: the operator's own answer]" if r.get("sensitive") else ""
            if r.get("provenance") == formfill.AGENT:
                mark += "  [YOUR answer, not the operator's — the approval card marks it as not confirmed by them]"
            if action == formfill.CHECK and r.get("group_field"):
                # protoAgent #4951+: the question is ONE field; browser_select ticks an option (never unticks).
                ticks = r.get("ticks") or []
                loc = r.get("select_field") or target
                q = "'" if '"' in loc else '"'
                todo = (
                    "; ".join(f'browser_select(field={q}{loc}{q}, option_text="{t}")' for t in ticks)
                    if ticks
                    else "tick none"
                )
                out.append(
                    f"  {i}. [check]  {target} -> {', '.join(ticks) or '(none)'}  ({todo}; leave every other option "
                    f"unticked — browser_click an option's label unticks it){mark}"
                )
                continue
            if action == formfill.CHECK:
                ticks = [c.get("target") or c.get("label", "") for c in r.get("checks") or []]
                todo = ("browser_click to tick: " + ", ".join(ticks)) if ticks else "tick none"
                out.append(f"  {i}. [check]  {target} -> {value}  ({todo}; leave every other box unticked){mark}")
                continue
            if r.get("autocomplete"):
                out.append(
                    f"  {i}. [select] {target} -> {value}  ({formfill.AUTOCOMPLETE_NOTE} "
                    f"Search text: {r.get('search') or value!r}.)"
                )
                continue
            if r.get("kind", "").lower() in {"radio", "radio-group"}:
                out.append("     Read back checked=true (or aria-checked=true) and the selected value after filling.")
            shown = value if action != formfill.UPLOAD else f"{value}  (browser_upload this file)"
            # A self-ID select whose options the reader couldn't list (options_unknown) is planned with
            # the stored decline wording verbatim — which is usually NOT the form's exact option text. Tell
            # the filler to pick the form's OWN decline-to-answer option, and that verify_fill accepts any
            # decline wording for this field, so a wording mismatch here isn't treated as a real mismatch.
            if (
                action == formfill.SELECT
                and r.get("options_unknown")
                and formfill._norm_option(value) in formfill._DECLINE_FORMS
            ):
                out.append(
                    f"  {i}. [{action}] {target} -> {shown}  "
                    "(options weren't readable; pick the form's OWN decline-to-answer option — "
                    f'browser_select option_text "{r.get("option_text") or value}" tries each wording in turn — '
                    "careercoach_verify_fill accepts any decline wording for this field)"
                )
            elif action == formfill.SELECT and r.get("option_text"):
                out.append(
                    f'  {i}. [{action}] {target} -> {shown}  (browser_select option_text "{r["option_text"]}": '
                    f"the form may word it either way){mark}"
                )
            else:
                out.append(f"  {i}. [{action}] {target} -> {shown}{mark}")
    else:
        out.append("  (nothing to fill from saved answers)")

    out += [
        "",
        "Then re-read the form with browser_form_read and call "
        f'careercoach_verify_fill("{sid}", <that JSON>). Repeat until VERIFIED.',
        "",
        "Ask the operator about ONLY these:",
    ]
    if not unmapped and not unconfirmed:
        out.append("  (nothing — every required field has a confirmed answer; fill without asking)")
    for u in unmapped:
        req = "required" if u.get("required") else "optional"
        label = u.get("label", "")
        loc = u.get("target")
        head = label if (not loc or loc == label) else f"{label} [{loc}]"  # name the field when its label is shared
        line = f"  - {head} ({req}): {u.get('reason', 'no confirmed answer')}."
        if u.get("agent_answer"):
            line += f" Not filled: {u['agent_answer']!r} is your answer, not theirs."
        if u.get("answer"):
            line += f" Your answer {u['answer']!r} matched no option."
        if u.get("options"):
            opts = ", ".join(str(o) for o in u["options"][:12])
            more = "" if len(u["options"]) <= 12 else f", … (+{len(u['options']) - 12} more)"
            line += f" Options: {opts}{more}"
        out.append(line)
    for u in unconfirmed:
        out.append(
            f"  - {u.get('label', '')}: you have a DRAFT answer ({u.get('key', '')}={u.get('draft', '')!r}); "
            "confirm it with careercoach_confirm_answers before it can fill."
        )
    return "\n".join(out)


def _kit_handoff(ats: str) -> str:
    return (
        f"KIT HANDOFF — browser fill is off for {ats or 'unknown ATS'}. "
        "careercoach_plan_fill is disabled for this ATS. Build the apply kit: "
        "careercoach_render_resume → browser_open (local file:// URL) → browser_pdf; keep the PDF path. "
        "Then write a cover letter only if the posting asks, then collect confirmed answers from "
        'careercoach_answers(action="get"). Only THEN call careercoach_save_apply_kit with all three together: '
        "resume_path=PDF path, cover_letter=letter text, answers_json=question-to-answer object/dict or JSON string. "
        'If no letter is needed, pass cover_letter="" and cover_letter_needed=false; '
        "set no_form_questions=true only if there genuinely are no form questions. "
        "If the reply says DRAFT, fill in the listed missing parts and save again with all three; report blockers. "
        "The operator fills the form from the Career Coach view using copy buttons. "
        "To opt into browser fill (beta), add the ATS type to the browser_fill setting "
        "(greenhouse, lever, ashby, workable). Unknown ATS types cannot be enabled. Never auto-submit."
    )


def _operator_said(state):
    """What the operator said in this conversation (``provenance.operator_utterances``), read from the
    injected graph state. No state — a direct call, an old host — reads as "nothing": every extra
    answer is then the agent's, which fails CLOSED (a legal answer can't verify)."""
    from .applying import provenance

    try:
        return provenance.operator_utterances(state)
    except Exception:  # noqa: BLE001 — a malformed state is "the operator said nothing"
        return []


def _seed_answers(registry) -> list[str]:
    """Seed the operator's starter answers from their profile and Settings, returning the keys created
    or promoted. The ONE seeding entry point every apply tool calls, so the starter drafts exist
    whatever order the tools run in — a names-only seed no longer leaves the store "not empty" and
    blocks the rest. Seeds the self-ID declines, the unambiguous contact pieces (email / phone /
    LinkedIn), the location and recorded work authorization as DRAFTS, and the name keys CONFIRMED when
    the profile name and the ``full_name`` setting agree (DRAFTS when they name two different people).
    Idempotent: ``answers.seed_from_profile`` never overwrites, demotes, or touches a confirmed entry.
    Never raises — an unreadable store is reported by careercoach_answers."""
    from .record import answers, profile

    try:
        return answers.seed_from_profile(profile.load_profile(), str(registry.config.get("full_name", "") or ""))
    except Exception as e:  # noqa: BLE001 — an unreadable store is reported by careercoach_answers
        log.info("[careercoach] answers not seeded: %s", e)
        return []


# Browser tools that only READ the page. Any other browser_* call may change what a form holds, so a
# form read taken before it no longer describes the page.
_READ_ONLY_BROWSER = frozenset(
    {"browser_form_read", "browser_snapshot", "browser_get_text", "browser_get_value", "browser_get_url",
     "browser_get_title", "browser_screenshot", "browser_wait", "browser_scroll", "browser_tabs", "browser_find"}
)  # fmt: skip


def _latest_form_read(state) -> tuple[list | None, str]:
    """``(fields, error)`` from the newest ``browser_form_read`` result in the conversation — the
    browser's own output, which the model can't edit. ``(None, "")`` when there is none (or it won't
    parse); ``(None, error)`` when a browser action ran after it, so it no longer shows the page."""
    from .applying import provenance

    msgs = provenance._messages(state)
    names: dict[str, str] = {}
    for m in msgs:
        if provenance._kind(m) == "ai":
            for tc in provenance._get(m, "tool_calls") or []:
                if isinstance(tc, dict) and tc.get("id"):
                    names[str(tc["id"])] = str(tc.get("name") or "")
    stale = False
    for m in reversed(msgs):
        if provenance._kind(m) != "tool":
            continue
        name = names.get(str(provenance._get(m, "tool_call_id") or "")) or str(provenance._get(m, "name") or "")
        if name == "browser_form_read":
            text = provenance._text_of(provenance._get(m, "content"))
            fields, err = _parse_form_json(text)
            if err and "[" in text and "]" in text:
                fields, err = _parse_form_json(text[text.index("[") : text.rindex("]") + 1])
            if err:
                return None, ""
            if stale:
                return None, (
                    "NOT verified — a browser action ran after your last browser_form_read, so that read no longer "
                    "shows the page. Re-read the form with browser_form_read now, then verify again."
                )
            return fields, ""
        if name.startswith("browser_") and name not in _READ_ONLY_BROWSER:
            stale = True
    return None, ""


def _core_form_read(state):
    """The form as the browser reads it right now, from the session this agent is filling — or
    ``None`` when the host doesn't offer that (a core before protoAgent #4957, agent_browser off,
    host-free) or the read failed. Uses the ``agent_browser.client`` service:
    ``make.for_agent_session(state).form_read()`` (the same session and per-session guard as the
    ``browser_*`` tools; ``Result.value`` is the field list, no content markers). Called from the
    SYNC verify tool — never on the event loop, where it could wait behind an in-flight browser tool."""
    try:
        from graph import sdk
    except Exception:  # noqa: BLE001 — host-free / no SDK
        return None
    lookup = getattr(sdk, "service", None)
    if not callable(lookup):
        return None
    try:
        make = lookup("agent_browser.client")
    except Exception:  # noqa: BLE001
        return None
    for_agent = getattr(make, "for_agent_session", None)
    if not callable(for_agent):
        return None  # a core with the client but not the agent-session read
    try:
        result = for_agent(state).form_read()
    except Exception as e:  # noqa: BLE001 — e.g. ValueError: per_session with no session id
        log.info("[careercoach] core form_read unavailable, using the conversation's read: %s", e)
        return None
    if getattr(result, "ok", False) is not True:
        log.info(
            "[careercoach] core form_read failed (%s): %s", getattr(result, "kind", ""), getattr(result, "error", "")
        )
        return None
    value = getattr(result, "value", None)
    return value if isinstance(value, list) else None


def _differs(a: list, b: list) -> int:
    """How many fields hold a different value in two reads of one form (by field identity)."""
    from .applying import formfill

    def values(fields):
        return {formfill._ident_key(f): formfill._present_value(f) for f in fields if isinstance(f, dict)}

    va, vb = values(a), values(b)
    return sum(1 for k in set(va) | set(vb) if formfill._norm(va.get(k, "")) != formfill._norm(vb.get(k, "")))


def _verify_read(session: dict, form_json: str, state) -> tuple[list | None, str, str]:
    """``(fields, note, error)``: the read-back verify diffs, by trust. First the browser itself
    (``_core_form_read``), then the newest ``browser_form_read`` result in the conversation — either
    way the model's ``form_json`` copy is ignored, and the note says so when the copy differed. Only
    with neither does the copy count, and then it must still hold every field the form had at plan
    time (``formfill.lost_fields``): in the 2026-11-09 eval a 7.3 KB read became 3.8 KB in the call."""
    from .applying import formfill

    copy, copy_err = _parse_form_json(form_json) if (form_json or "").strip() else (None, "")
    fields, where = _core_form_read(state), "the browser's own read of the form"
    if fields is None:
        fields, err = _latest_form_read(state)
        if err:
            return None, "", err
        where = "your latest browser_form_read result"
    if fields is not None:
        note = f"(Checked against {where}.)"
        if copy is not None and _differs(copy, fields):
            note = (
                f"(Checked against {where}, not the form_json you passed: your copy differed in "
                f"{_differs(copy, fields)} field(s). Pass the read verbatim, or leave form_json empty.)"
            )
        return fields, note, ""
    if copy_err or copy is None:
        return None, "", copy_err or "No form JSON given. Re-read the form with browser_form_read and pass that array."
    lost = formfill.lost_fields(session, copy)
    if lost:
        shown = ", ".join(repr(x) for x in lost[:8]) + (f", … (+{len(lost) - 8} more)" if len(lost) > 8 else "")
        return (
            None,
            "",
            (
                f"NOT verified — the form JSON you passed is missing {len(lost)} field(s) the form had when it was "
                f"planned: {shown}. Pass the COMPLETE array browser_form_read returned, verbatim (or re-plan if the "
                "form itself changed)."
            ),
        )
    return copy, "", ""


def _register_formfill_tools(registry) -> None:
    from .record import answers
    from .applying import formfill

    @tool
    def careercoach_plan_fill(
        form_json: str,
        company: str,
        role: str,
        extra_answers: str = "",
        ats: str = "",
        state: Annotated[Any, InjectedState] = None,
    ) -> str:
        """Plan a job-form fill from ONLY the operator's confirmed standard answers plus `extra_answers` (JSON object:
        field id/name/label → the value THE OPERATOR GAVE in this chat; a value they didn't say is marked as yours on
        the approval card, and never answers a legal/attestation question). `form_json`: the exact array
        browser_form_read returned. `ats` is the
        ATS type you're applying through (greenhouse/lever/ashby/workable — the one careercoach_prepare_application or
        ats.detect reported); `ats="ashby"` also adds a required résumé upload first. Returns a session_id, ordered
        fill rows, and an "Ask the operator about ONLY these" list. A draft never fills; a select answer is never
        fuzzy-matched. Requires this ATS in the browser_fill beta setting; otherwise returns the apply-kit handoff
        without creating a session (an empty or unlisted ATS is off). The full loop: apply-form skill."""
        try:
            from .applying.ats import fill_enabled

            if not fill_enabled(ats, registry.config.get("browser_fill", "")):
                return _kit_handoff((ats or "").strip().lower())
            fields, err = _parse_form_json(form_json)
            if err:
                return err
            extra, err = _parse_extra_answers(extra_answers)
            if err:
                return err
            ats_norm = (ats or "").strip().lower()
            resume_ready = _resume_renderable() if ats_norm == "ashby" else True
            company_s, role_s = (company or "").strip(), (role or "").strip()
            _seed_answers(registry)
            plan = formfill.build_plan(
                fields,
                answers.confirmed(),
                extra,
                ats=ats_norm,
                resume_ready=resume_ready,
                company=company_s,
                role=role_s,
                operator_said=_operator_said(state),
            )
            formfill.update_session(plan["session_id"], company=company_s, role=role_s)
            return _render_plan(plan, company or "", role or "")
        except Exception as e:  # noqa: BLE001 — a tool never raises
            return f"Could not build a fill plan: {e}"

    @tool
    def careercoach_verify_fill(
        session_id: str, form_json: str = "", state: Annotated[Any, InjectedState] = None
    ) -> str:
        """Diff a filled form against the careercoach_plan_fill `session_id`: re-read it with browser_form_read AFTER
        your last browser change, then call this. It checks the page's own read-back (your latest browser_form_read
        result, or the browser itself where the host allows), not a copy; `form_json` is only used when neither is
        available and must then be that read verbatim. Returns VERIFIED or the mismatches and blank required fields;
        whitespace, case, phone formatting and upload paths are ignored. Only the latest check counts — fix and
        re-run until VERIFIED."""
        try:
            sid = (session_id or "").strip()
            session = formfill.load_session(sid)
            if session is None:
                return (
                    f"No fill plan found for session {sid!r}. Run careercoach_plan_fill first and use the "
                    "session_id it returns."
                )
            fields, source, err = _verify_read(session, form_json, state)
            if err:
                return err
            mismatches, readback = formfill.review(session, fields)
            formfill.record_verification(sid, mismatches, readback)
            if not mismatches:
                out = "VERIFIED — every field matches the plan, no required field is empty, and nothing outside the plan is filled."
                page = [r for r in readback if r.get("from") in {"page", "derived"}]
                if page:
                    out += (
                        f" {len(page)} value(s) were already on the page or filled by it, not from your answers: "
                        + "; ".join(f"{r['label']} = {r['value']!r}" for r in page[:8])
                        + ". The approval card marks them."
                    )
                mine = [r for r in readback if r.get("from") == "agent"]
                if mine:
                    out += (
                        f" {len(mine)} value(s) are your answers, not ones the operator gave in this conversation: "
                        + "; ".join(f"{r['label']} = {r['value']!r}" for r in mine[:8])
                        + ". The approval card marks them as not confirmed by the operator."
                    )
                if source:
                    out += f" {source}"
                return out
            lines = [f"NOT verified — {len(mismatches)} field(s) need fixing:"]
            for i, m in enumerate(mismatches, 1):
                label = m.get("label", "")
                loc = m.get("target")
                # name the field by its locator when its label is shared by another field
                where = label if (not loc or loc == label) else f"{label} [{loc}]"
                lines.append(f"  {i}. {where}: expected {m.get('expected', '')!r}, found {m.get('actual', '')!r}")
                if m.get("reason"):
                    lines.append(f"     {m['reason']}")
            lines.append(
                "Fix these (browser_select / browser_fill / browser_upload), then re-read the form and verify again."
            )
            if source:
                lines.append(source)
            return "\n".join(lines)
        except Exception as e:  # noqa: BLE001 — a tool never raises
            return f"Could not verify the fill: {e}"

    registry.register_tools([careercoach_plan_fill, careercoach_verify_fill])


# ── ATS schema prep: fetch the PUBLIC question schema before opening the page (#4032 phase 4a) ─
# Greenhouse publishes each job's application questions on its public Job Board API. Fetching them up
# front lets the coach prepare every answer it already holds and surface ONLY the genuinely new
# required questions to the operator — before a browser is even opened. URL detection + schema→field
# conversion live in applying/ats.py (host-free, tested); the one network call (httpx) is there too and never
# raises. This tool is the thin async surface. The schema plan is PREPARATION: the live read-back diff
# (browser_form_read → careercoach_plan_fill → careercoach_verify_fill) stays mandatory before submit.
def _register_prepare_tool(registry) -> None:
    @tool
    async def careercoach_prepare_application(url: str, company: str = "", role: str = "") -> str:
        """Before opening a posting `url`, prepare answers from the ATS's public question schema. Greenhouse
        (job-boards./boards.greenhouse.io/<board>/jobs/<id>): a plan from CONFIRMED answers only plus an "Ask the
        operator about ONLY these" list. Browser fill defaults off: return an apply-kit handoff, retaining
        Greenhouse questions and confirmed answers for the kit. Enable an ATS via the browser_fill beta setting
        to use the live-form path. Preparation only — the live read-back (browser_form_read → careercoach_plan_fill → fill →
        careercoach_verify_fill) is still required before any submit."""
        from .record import answers
        from .applying import ats, formfill

        try:
            detected = ats.detect(url)
            ats_name = detected["ats"] if detected else ""
            enabled = ats.fill_enabled(ats_name, registry.config.get("browser_fill", ""))
            if enabled:
                # Opted in: the agent MUST pass this ats to careercoach_plan_fill, which refuses any
                # ATS not in the browser_fill setting (an empty ats counts as off). Name it in the
                # live-form path so the fill session can actually start.
                live_path = (
                    "Open the application in the browser and use the live-form path: browser_form_read → "
                    f'careercoach_plan_fill(form_json, company, role, ats="{ats_name}") → fill → '
                    "careercoach_verify_fill."
                )
            else:
                live_path = _kit_handoff(ats_name)
            if not detected:
                return f"{url!r} isn't a recognised Greenhouse job URL, so there's no public schema to prepare from. {live_path}"
            if not enabled and ats_name != "greenhouse":
                return live_path
            if ats_name == "lever":
                return f"This is a Lever job. Open apply_url directly: {detected['apply_url']}. {live_path}"
            if detected.get("ats") == "workable":
                return (
                    f"This is a Workable job ({detected['company']}/{detected['job_id']}). "
                    f"Open apply_url directly: {detected['apply_url']} instead of clicking Apply on the overview. "
                    'Use browser_form_read → careercoach_plan_fill(form_json, company, role, ats="workable") → '
                    "fill → browser_form_read again → careercoach_verify_fill. "
                    "Read back the checked state of every radio/radio-group; "
                    "a successful click is not proof of selection."
                )
            if detected.get("ats") == "ashby":
                org, ashby_id = detected.get("board") or "?", detected.get("job_id") or "?"
                return (
                    f"This is an Ashby job ({org}/{ashby_id}). Ashby publishes no public per-job "
                    "application-form schema — its posting API returns only job-listing metadata — so "
                    "there is nothing to prepare up front and the coach does NOT scrape the page. Use the "
                    "live-form path: open the application, then browser_form_read → "
                    'careercoach_plan_fill(form_json, company, role, ats="ashby") → fill with the résumé '
                    "UPLOAD FIRST → browser_form_read again → careercoach_verify_fill, until the read-back "
                    "diff is empty. Ashby always requires a résumé FILE, and its 'autofill from résumé' "
                    "can overwrite fields, so every field must be re-read AFTER the upload."
                )
            board, job_id = detected.get("board"), detected.get("job_id")
            api_json = None
            open_line = ""
            if not board:
                # A company careers page embedding the job (?gh_jid=). Its form lives in a Greenhouse
                # iframe the form reader can't see, so find the board and open the embed form directly.
                board, api_json = await ats.resolve_board(url, job_id, company or "")
                if not board:
                    return (
                        f"Found a Greenhouse job id ({job_id}) on a company careers page, but not its board "
                        "token, so the public schema can't be fetched and the form sits in an iframe the "
                        "form reader can't see. Open the page, read the iframe's address with browser_eval "
                        "(document.querySelector('iframe[src*=\"greenhouse\"]').src) and take its for=<board> "
                        f"value, then browser_open https://job-boards.greenhouse.io/embed/job_app?for=<board>&token={job_id} "
                        f"and call careercoach_prepare_application again with that URL. {live_path}"
                    )
                open_line = (
                    f"This careers page embeds the form in an iframe the form reader can't see. Open "
                    f"apply_url directly instead: {ats.embed_url(board, job_id)}\n"
                )
            elif detected.get("apply_url"):
                open_line = f"Open apply_url directly: {detected['apply_url']}\n"
            if api_json is None:
                api_json, err = await ats.fetch_schema(board, job_id)
                if err:
                    return f"{open_line}Couldn't prepare from the Greenhouse schema: {err} {live_path}"
            fields = ats.greenhouse_fields(api_json)
            if not fields:
                return f"{open_line}The Greenhouse schema had no fillable questions to prepare from. {live_path}"

            if not enabled:
                confirmed = answers.confirmed()
                lines = [live_path, "", "Greenhouse public-schema questions and confirmed answers for the kit:"]
                for field in fields:
                    key = formfill.classify(field)
                    value = confirmed.get(key) if key else None
                    label = field.get("label") or field.get("name") or "Question"
                    requirement = "required" if field.get("required") else "optional"
                    lines.append(
                        f"  - {label} ({requirement}): {value or 'no confirmed answer; ask the operator if needed'}"
                    )
                return "\n".join(lines)

            company_s, role_s = (company or "").strip(), (role or "").strip()
            _seed_answers(registry)
            # Fold the posting URL into the session id: prepare lets company/role default to "", so
            # without the URL two different postings with identical questions would share one id and
            # one verification slot — a grant for A could then be spent on B (bd-ywmm.4).
            plan = formfill.build_plan(
                fields, answers.confirmed(), company=company_s, role=role_s, posting=(url or "").strip(), live=False
            )
            formfill.update_session(plan["session_id"], company=company_s, role=role_s)
            title = (api_json.get("title") if isinstance(api_json, dict) else "") or ""
            preamble = (
                f"Prepared from the Greenhouse public schema for {title or 'this role'} "
                f"(board {board!r}, job {job_id}). This is PREPARATION — resolve the questions below with "
                "the operator now, but the live read-back is still required before any submit: browser_form_read → "
                'careercoach_plan_fill(form_json, company, role, ats="greenhouse") → fill → careercoach_verify_fill.\n'
            )
            return open_line + preamble + "\n" + _render_plan(plan, company or "", role or title)
        except Exception as e:  # noqa: BLE001 — a tool never raises
            return f"Could not prepare the application: {e}"

    registry.register_tool(careercoach_prepare_application)


# ── the HARD submit gate: operator approval card (interrupt) + submit-click middleware (#4032 3c) ─
# Phase 3's non-goal is "submitting without explicit operator consent". A skill line can't enforce
# that and neither can a tool the agent calls on its own, so consent comes from the operator through
# an interrupt the model can't forge, and submit clicks are BLOCKED unless that consent exists.
# Pure logic (grant state + submit detection) lives in applying/submitgate.py (host-free, tested); these are
# the thin agent/host surface. This is defense in depth OVER the browser tools — it does not sandbox
# the browser, and the operator can still submit by hand in the visible browser.
def _turn_is_headless() -> bool:
    """Whether this turn has no operator who could answer an approval card.

    An ``interrupt`` only resolves inside a resumable graph run — one carrying a checkpointer and a
    thread to resume (an interactive chat turn). Called outside one — a headless/autonomous turn
    (the ``apply`` workflow, a background surface, a cron'd fleet member), or host-free — there's no
    operator to pause for, so ``request_submit`` refuses rather than hang a turn no one will answer.
    An explicit host headless/autonomous flag on the run config wins if present. Guarded: fails
    CLOSED (treats the turn as headless) when the signal can't be read."""
    try:
        from langgraph.config import get_config
    except Exception:  # noqa: BLE001 — no langgraph: an interrupt can't be answered at all
        return True
    try:
        cfg = get_config()
    except Exception:  # noqa: BLE001 — outside a runnable context → no operator to ask
        return True
    configurable = (cfg.get("configurable") or {}) if isinstance(cfg, dict) else {}
    if any(bool(configurable.get(k)) for k in ("headless", "is_headless", "autonomous", "is_autonomous")):
        return True
    return not configurable.get("thread_id")


def _submitgate_interrupt(payload: dict):
    """Pause the turn with ``langgraph.types.interrupt`` and return the operator's answer. Imported
    lazily and guarded like every other host seam. The ``GraphInterrupt`` it raises to pause is a
    bubble-up signal the graph runtime must receive, so it is NEVER caught here (see ``_is_graph_bubble``)."""
    from langgraph.types import interrupt

    return interrupt(payload)


def _is_graph_bubble(exc: BaseException) -> bool:
    """Whether ``exc`` is langgraph's pause/resume bubble-up (``GraphBubbleUp`` — base of
    ``GraphInterrupt``). A tool catching one would break the human-in-the-loop pause, so the submit
    tool re-raises it instead of turning it into a string. Guarded: no langgraph → nothing bubbles."""
    try:
        from langgraph.errors import GraphBubbleUp
    except Exception:  # noqa: BLE001
        return False
    return isinstance(exc, GraphBubbleUp)


# Explicit approve words only — default-deny, modelled on the delegates consent path. Anything
# that isn't an unambiguous yes is a decline, so a vague or empty answer never authorizes a submit.
_SUBMIT_APPROVE_WORDS = frozenset(
    {"approve", "approved", "yes", "y", "ok", "okay", "confirm", "confirmed", "allow", "accept", "submit"}
)


def _is_submit_approval(answer) -> bool:
    """Parse an interrupt answer into approve (``True``) / decline (``False``). Accepts a bare
    string, a bool, or a choice object (``{"choice": "approve"}`` / ``value`` / ``decision`` / …).
    Default-deny: only an explicit approve returns ``True``."""
    value = answer
    if isinstance(answer, dict):
        for key in ("choice", "value", "decision", "action", "response", "answer", "approved"):
            if answer.get(key) not in (None, ""):
                value = answer.get(key)
                break
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in _SUBMIT_APPROVE_WORDS


def _submit_ready(session, session_id: str) -> tuple[bool, str]:
    """Whether a fill session is safe to authorize for submit: it must be VERIFIED — its latest
    ``careercoach_verify_fill`` read-back diff was empty, AND that verification describes the plan as
    it stands now. "Changed since it was verified" is enforced upstream: ``formfill`` resets
    verification on every ``build_plan`` write, so a re-plan of this session comes back unverified
    until read back again. Verification is also EXCLUSIVE — planning or verifying any other form
    clears this one — so a grant for form A reads as not-verified here once form B is planned. A plan
    that was re-planned or superseded since its last verification is refused WITHOUT asking the
    operator. This is the pre-interrupt gate; the grant itself binds to the specific verification
    EVENT (``formfill.current_verification``), so submit safety does not depend on session ids being
    unique per application. Returns ``(ok, reason)`` — ``reason`` is empty when ``ok``."""
    if not isinstance(session, dict):
        return False, "no fill plan was found for this session."
    if not session.get("verified"):
        return False, (
            "this form isn't VERIFIED — its latest read-back diff wasn't empty, or the plan was "
            "re-planned or changed since it was last verified."
        )
    return True, ""


def _submit_approval_card(session, session_id: str) -> dict:
    """The approval card an operator sees in the interrupt: company, role, and the FULL read-back —
    every field the form holds as it was verified, not only the planned ones — with the values that
    are not from the operator's answers (pre-filled or derived by the page, or ENTERED BY THE AGENT:
    an extra answer the operator never gave in this conversation) and the legal / eligibility /
    attestation answers marked, plus the explicit choices. Only an extra answer whose value the
    operator said reads "your answer for this application". A session verified before
    the read-back was recorded falls back to the planned rows."""
    from .applying import formfill

    readback = session.get("last_readback") if isinstance(session, dict) else None
    fields: list[dict] = []
    table_lines: list[str] = []
    table_rows: list[list[str]] = []
    notes = {
        "page": "NOT from your answers: already on the page",
        "derived": "NOT from your answers: filled by the page from your location",
        "extra": "your answer for this application",
        # An extra answer whose value the operator never gave in this conversation (provenance.py).
        "agent": "entered by the agent — not confirmed by you",
        "file": "file the coach attached",
    }
    if isinstance(readback, list):
        for r in readback:
            if not isinstance(r, dict):
                continue
            label, value, origin = str(r.get("label", "")), str(r.get("value", "")), str(r.get("from", ""))
            marks = [notes[origin]] if origin in notes else []
            if r.get("sensitive"):
                marks.append("LEGAL / ELIGIBILITY: you are attesting to this")
            fields.append({"label": label, "value": value, "from": origin, "sensitive": bool(r.get("sensitive"))})
            shown = value + (f"  [{'; '.join(marks)}]" if marks else "")
            table_lines.append(f"  {label} -> {shown}")
            table_rows.append([label, shown])
    else:
        for r in session.get("rows", []) if isinstance(session, dict) else []:
            if not isinstance(r, dict) or r.get("action") == formfill.SKIP:
                continue
            label = str(r.get("label", ""))
            value = str(r.get("value", ""))
            action = str(r.get("action", ""))
            fields.append({"label": label, "value": value, "action": action})
            shown = f"{value}  (upload)" if action == formfill.UPLOAD else value
            table_lines.append(f"  {label} -> {shown}")
            table_rows.append([label, shown])
    flagged = sum(1 for f in fields if f.get("from") in {"page", "derived", "agent"} or f.get("sensitive"))

    company = str((session or {}).get("company") or "").strip()
    role = str((session or {}).get("role") or "").strip()
    who = " — ".join(x for x in (role, company) if x) or "this application"
    heading = "Everything the form holds:" if isinstance(readback, list) else "Planned answers:"
    check = f"\n\nCheck the {flagged} marked value(s) before you approve." if flagged else ""
    prompt = (
        f"Submit this job application? ({who})\n\n"
        + (heading + "\n" + "\n".join(table_lines) if table_lines else "(no planned fields)")
        + check
        + "\n\nApprove to authorize ONE submit click (valid 120s); decline to stop."
    )
    return {
        # Core's approval shape (see `_handoff_card`): the summary as prose, the planned answers as
        # the detail block, and Approve / Decline buttons whose values `_is_submit_approval` reads.
        "kind": "approval",
        "type": "careercoach_submit_approval",
        "title": "Approve submitting this job application?",
        "description": (
            f"Submit this job application? ({who})"
            + check
            + "\n\nApprove to authorize ONE submit click (valid 120s); decline to stop."
        ),
        "detail": "\n".join(table_lines) if table_lines else "(no planned fields)",
        "options": [
            {"label": "Approve submit", "value": "approve", "primary": True},
            {"label": "Decline", "value": "decline"},
        ],
        # A structured rendering of the SAME non-SKIP, upload-marked rows the `detail` block carries,
        # for the protoAgent display renderer (protoAgent#4405). Older consoles/clients ignore this
        # key and fall back to `detail`/`prompt` unchanged; the shape follows the core table bounds.
        "display": {
            "component": "table",
            "props": {"columns": ["Field", "Value"], "rows": table_rows},
        },
        "company": company,
        "role": role,
        "session_id": session_id,
        "fields": fields,
        "prompt": prompt,
    }


def _register_submit_gate(registry, fill_on: bool) -> None:
    """Register ``careercoach_request_submit`` (the operator-approval tool) and the middleware that
    blocks submit-like browser calls without a live grant. The middleware is the enforcement and is
    ALWAYS registered (unchanged) — with browser fill off and no request_submit tool there is no way
    to mint a grant, so it default-denies every submit-like browser call. The approval tool is one of
    the browser-fill tools, so it registers only when ``browser_fill`` enables at least one ATS."""
    from .applying import formfill, submitgate

    @tool
    def careercoach_request_submit(session_id: str) -> str:
        """Ask the operator to approve submitting a filled application; only on explicit approval, unlock exactly one
        submit click for 120s. A hard gate: submit-like browser calls are blocked without it (an "Apply" button that
        only opens the form isn't). Refuses without asking unless the careercoach_plan_fill `session_id` is VERIFIED
        and unchanged since; refuses on headless/autonomous turns."""
        try:
            sid = (session_id or "").strip()
            session = formfill.load_session(sid)
            if session is None:
                return (
                    f"No fill plan found for session {sid!r}. Run careercoach_plan_fill, fill the form, "
                    "and careercoach_verify_fill until VERIFIED before requesting submit."
                )
            ready, reason = _submit_ready(session, sid)
            if not ready:
                return (
                    f"Submit not authorized — {reason} Fix the form and run careercoach_verify_fill until "
                    "it reports VERIFIED, then request submit again."
                )
            if _turn_is_headless():
                return (
                    "Submit not authorized: this is a headless or autonomous turn with no operator to "
                    "approve it. I will not submit an application without an explicit operator approval — "
                    "run this again in an interactive session, or submit by hand in the browser."
                )
            # Capture the verification event the operator is about to approve. The grant binds to this
            # exact (session_id, verification_id) pair, not to the session id alone — so it authorizes
            # ONLY this read-back, never a later one or a colliding form's.
            vid = formfill.current_verification(sid)
            if not vid:
                return (
                    "Submit not authorized — this form isn't VERIFIED right now. Run "
                    "careercoach_verify_fill until it reports VERIFIED, then request submit again."
                )
            answer = _submitgate_interrupt(_submit_approval_card(session, sid))
            if _is_submit_approval(answer):
                # If the verification changed while the approval card was open — a re-plan, a
                # re-verification, or another form read back — the approval no longer matches the
                # current form, so refuse rather than grant against a stale event.
                if formfill.current_verification(sid) != vid:
                    return (
                        "Submit not authorized — the form was re-planned or re-verified while the "
                        "approval card was open, so the approval no longer matches the current form. "
                        "Run careercoach_verify_fill until VERIFIED, then request submit again."
                    )
                submitgate.grant(sid, vid)
                return (
                    "Submit authorized for one click within 120s: click the form's submit button now, "
                    "then browser_form_read/snapshot to confirm the confirmation page."
                )
            return "Operator declined; do not submit."
        except Exception as e:  # noqa: BLE001 — a tool returns a readable string, never raises…
            if _is_graph_bubble(e):  # …except langgraph's pause signal, which must reach the runtime
                raise
            return f"Could not request submit approval: {e}"

    if fill_on:  # a browser-fill tool — registers only when browser_fill enables an ATS
        registry.register_tool(careercoach_request_submit)
    _register_submit_middleware(registry)  # enforcement is always on (the submit gate is unchanged)


def _core_gate_service():
    """The core browser gate's ``agent_browser.add_gate_policy`` service, or ``None``.

    Resolved at call time, never at ``register()`` (plugins load in no fixed order, and a reload can swap
    the provider in or out). ``None`` on a core older than the seam, with agent_browser off, or host-free."""
    try:
        from graph import sdk
    except Exception:  # noqa: BLE001 — host-free / no SDK
        return None
    lookup = getattr(sdk, "service", None)
    if not callable(lookup):
        return None
    try:
        return lookup("agent_browser.add_gate_policy")
    except Exception:  # noqa: BLE001
        return None


def _register_submit_middleware(registry) -> None:
    """The enforcement: an ``AgentMiddleware`` that intercepts every tool call.

    On a core whose browser plugin offers the action-gate seam (``agent_browser.add_gate_policy``), the
    middleware registers careercoach's policy with it and lets browser calls through: the CORE resolves
    what each click / Enter / eval really hits (a ``@eN`` ref included) and runs the policy, which
    allows a submit the operator approved on the careercoach card (spending the grant, so there is one
    card, not two) and denies any other submit (``submitgate.core_policy_decision``). The argument-text
    check stays as a floor on that path: a call that reads as a submit by its arguments still needs a
    live grant, so a page the core's probe can't read never lets a worded submit through.

    On an older core, without the seam, it short-circuits a submit-like call (judged by argument text)
    unless a live operator grant exists AND the session it was approved for is still VERIFIED (the grant
    is then consumed). Guarded like the profile middleware — if ``AgentMiddleware`` isn't importable
    (older host) the plugin still registers; it just can't block (the browser tools' own confirmations
    remain the only guard)."""
    try:
        from langchain.agents.middleware import AgentMiddleware
    except ImportError:  # pragma: no cover — no langchain agents
        log.debug("[careercoach] AgentMiddleware unavailable; submit gate middleware skipped")
        return

    from langchain_core.messages import ToolMessage

    from .applying import ats, formfill, submitgate

    BLOCKED = submitgate.BLOCKED

    class _SubmitGateMiddleware(AgentMiddleware):
        """With the core gate seam: register careercoach's policy and let the core decide (see
        ``_register_submit_middleware``). Without it, the fallback below:

        Block submit-like browser calls unless an operator grant is live AND still tied to the
        exact verification event it was approved for.

        A grant is one-shot and created only by ``careercoach_request_submit`` after the operator
        approves the interrupt — the model can't forge it. A ``browser_click`` carries no session
        id, so the gate can't read a session off the click itself; instead it checks the live grant's
        ``(session_id, verification_id)`` pair AGAINST ``formfill.current_verification`` — spending it
        only while that session's CURRENT verification is still the exact id granted. A grant whose
        plan was re-planned (id cleared), re-verified (new id), or displaced by a colliding form B's
        read-back (also a new id) is therefore inert, and can't authorize a submit against anything
        but the one form+read-back the operator saw. Binding to the verification_id — not the session
        id, which two forms can share — is what makes this hold even on an id collision. On a
        submit-like call with a matching grant the grant is consumed and the call runs; otherwise the
        call is short-circuited with a ``ToolMessage`` carrying the SAME ``tool_call_id`` (so the
        transcript stays valid) and the browser tool never runs. Every non-submit call passes through
        untouched."""

        def _blocked(self, request):
            """A ``ToolMessage`` to return instead of running the tool, or ``None`` to pass through."""
            call = getattr(request, "tool_call", None) or {}
            name = call.get("name", "")
            args = call.get("args", {})
            if not submitgate.is_submit_like(name, args):
                return None  # not submit-like — never touch it
            # A live grant alone isn't enough. The click names no session, so THIS is where the gate
            # checks the grant against the exact verification event it was approved for: the grant's
            # (session_id, verification_id) pair must still be the session's CURRENT verification in
            # formfill. A re-plan clears that id, and a re-verification — of this form OR of a form B
            # that collides onto its session id — mints a NEW id, so a stale grant no longer matches
            # and can't authorize a submit. Only on an exact match is the one-shot grant spent.
            grant = submitgate.active_grant()
            if grant is not None:
                sid, vid = grant
                if vid and formfill.current_verification(sid) == vid and submitgate.consume(sid, vid):
                    return None  # live grant for the still-current verification; let this call through
            return ToolMessage(content=BLOCKED, tool_call_id=call.get("id", ""), name=name)

        def _core_gate(self) -> bool:
            """Whether the core gate decides submits on this call (careercoach's policy registered
            with it). Re-checked per call: the provider can be reloaded, turned off or on."""
            return submitgate.ensure_core_policy(_core_gate_service(), formfill.current_verification, ats.detect)

        def _floor(self, request):
            """``(blocked, held)`` for the core-gate path. The core decides on the RESOLVED target, but
            if its probe can't read the page it sees no submit at all, so the old argument-text check
            stays as a floor: a call that reads as a submit by its arguments still needs a live grant
            for the current verification (else it's blocked here, as before). ``held`` is that grant,
            so the call spends it even when the core's policy never ran."""
            call = getattr(request, "tool_call", None) or {}
            name = call.get("name", "")
            # A BARE Enter names no target the arguments can judge, so its floor moves into the policy,
            # which sees the core's resolution of the focused element before the key is pressed: it
            # defers only to a positively resolved non-submit target and otherwise still needs the
            # grant (see ``_bare_enter``). Every other submit-like call meets the floor here, as before.
            if not submitgate.is_floor_submit(name, call.get("args", {})):
                return None, None
            held = submitgate.live_grant_for_current_verification(formfill.current_verification)
            if held is None:
                return ToolMessage(content=BLOCKED, tool_call_id=call.get("id", ""), name=name), None
            return None, held

        def _bare_enter(self, request) -> bool:
            call = getattr(request, "tool_call", None) or {}
            return submitgate.is_bare_enter(call.get("name", ""), call.get("args", {}))

        def _after_bare_enter(self, live) -> None:
            # The core runs the policy for every press it resolves. If it never did for this Enter,
            # the floor couldn't be applied: spend any live grant (fail closed) and say so.
            if not live.seen:
                log.warning("[careercoach] core gate never ran the submit policy for a bare Enter")
                held = submitgate.active_grant()
                if held is not None:
                    submitgate.consume(*held)

        def wrap_tool_call(self, request, handler):
            if self._core_gate():
                blocked, held = self._floor(request)
                if blocked is not None:
                    return blocked
                bare = self._bare_enter(request)
                with submitgate.core_gate_call(enter_floor=bare) as live:  # the policy is live for this call
                    try:
                        return handler(request)
                    finally:
                        if held is not None and not live.allowed:
                            submitgate.consume(*held)  # one grant, one submit-like call, either way
                        if bare:
                            self._after_bare_enter(live)
            blocked = self._blocked(request)
            return blocked if blocked is not None else handler(request)

        async def awrap_tool_call(self, request, handler):
            if self._core_gate():
                blocked, held = self._floor(request)
                if blocked is not None:
                    return blocked
                bare = self._bare_enter(request)
                with submitgate.core_gate_call(enter_floor=bare) as live:
                    try:
                        return await handler(request)
                    finally:
                        if held is not None and not live.allowed:
                            submitgate.consume(*held)
                        if bare:
                            self._after_bare_enter(live)
            blocked = self._blocked(request)
            if blocked is not None:
                return blocked
            return await handler(request)

    registry.register_middleware(lambda config: _SubmitGateMiddleware())


# ── the visible-browser handoff: the one step only a human can do (#4032 phase 4c) ─
# Where a human is genuinely required — a captcha, a login/sign-in, a legal attestation — the agent
# fills everything else and hands over a VISIBLE browser for that one step: the interactive Browser
# panel (agent_browser's live CDP screencast viewport in the console) or the real window the browser
# plugin's ``headed`` setting opens. Solving or bypassing a captcha is an explicit NON-GOAL, so this
# tool never touches one — it only pauses for the operator, with the same ``interrupt`` + headless
# refusal as the submit gate (and the same guarded, lazy import). Because a captcha or login can
# re-render the form and clear fields, a Done comes back with a MANDATORY read-back before any submit
# can be requested. It creates no grant and clicks nothing.
_HANDOFF_REASONS = {
    "captcha": "a captcha / 'confirm you're human' challenge",
    "login": "a login / sign-in step",
    "attestation": "a legal attestation or declaration you must personally agree to",
    "other": "a step only a human can complete",
}

# Explicit done words only — default-deny, like the submit gate's approve words. Anything that is not
# an unambiguous "done" is a cancel, so a vague or empty answer stops rather than marching on to submit.
_HANDOFF_DONE_WORDS = frozenset(
    {"done", "complete", "completed", "finish", "finished", "ready", "continue", "proceed", "ok", "okay", "yes"}
)


def _handoff_interrupt(payload: dict):
    """Pause the turn with ``langgraph.types.interrupt`` for the visible-browser handoff and return
    the operator's answer. Imported lazily and guarded like every other host seam. The
    ``GraphInterrupt`` it raises to pause is a bubble-up signal the runtime must receive, so it is
    NEVER caught here (see ``_is_graph_bubble``)."""
    from langgraph.types import interrupt

    return interrupt(payload)


def _is_handoff_done(answer) -> bool:
    """Parse a handoff answer into Done (``True``) / Cancel (``False``). Accepts a bare string, a
    bool, or a choice object (``{"choice": "done"}`` / ``value`` / ``decision`` / …). Default-deny:
    only an explicit Done returns ``True``, so an ambiguous answer never reads as "step completed"."""
    value = answer
    if isinstance(answer, dict):
        for key in ("choice", "value", "decision", "action", "response", "answer", "done"):
            if answer.get(key) not in (None, ""):
                value = answer.get(key)
                break
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in _HANDOFF_DONE_WORDS


def _handoff_card(session_id: str, reason: str) -> dict:
    """The card an operator sees in the handoff interrupt: what step to complete, in which visible
    browser, the reminder not to submit, and the explicit Done / Cancel choice."""
    what = _HANDOFF_REASONS[reason]
    prompt = (
        f"A step on this page needs you: {what}.\n\n"
        "Open the live page in a VISIBLE browser — the Browser panel (the live viewport in the "
        "console), or the real window if you've turned on the browser's `headed` setting — and "
        f"complete ONLY this one step ({reason}). The agent has already filled everything it can.\n\n"
        "Do NOT submit the application unless you mean to — submitting is approved separately through "
        "its own card. Choose Done once the step is complete, or Cancel to stop."
    )
    return {
        # Core's approval shape, so the console renders the prompt as prose with real Done / Cancel
        # buttons; any other dict reaches the operator as its raw repr. Each button resumes with its
        # `value`, which `_is_handoff_done` reads.
        "kind": "approval",
        "type": "careercoach_handoff",
        "title": "Finish one step in the visible browser",
        "description": prompt,
        "options": [{"label": "Done", "value": "done", "primary": True}, {"label": "Cancel", "value": "cancel"}],
        "reason": reason,
        "session_id": session_id,
        "prompt": prompt,
    }


def _register_handoff(registry) -> None:
    """Register ``careercoach_handoff`` — the visible-browser handoff. It shares the submit gate's
    ``interrupt`` + headless-refusal pattern but creates no grant and clicks nothing: it hands a
    human the page for the one step only they can do, then requires a fresh read-back before submit."""

    from .applying import formfill, submitgate

    @tool
    def careercoach_handoff(session_id: str, reason: str) -> str:
        """Hand the operator a visible browser for a step only a human can do; `reason`: captcha, login, attestation,
        other. It NEVER solves or bypasses a captcha and clicks nothing — never use it to get past a bot check. Pauses
        with Done/Cancel; refuses on headless turns. After Done, re-read with browser_form_read and
        careercoach_verify_fill(session_id) until VERIFIED before careercoach_request_submit."""
        try:
            sid = (session_id or "").strip()
            key = (reason or "").strip().lower()
            if key not in _HANDOFF_REASONS:
                return (
                    f"Unknown handoff reason {reason!r}. Use one of: {', '.join(_HANDOFF_REASONS)}. This hands "
                    "a human the step only they can do (a captcha, a login, a legal attestation); it never "
                    "solves or bypasses a captcha."
                )
            if _turn_is_headless():
                return (
                    f"Handoff not possible: this is a headless or autonomous turn with no operator to complete "
                    f"the {key} step in a visible browser. I can't and won't solve or bypass it myself — stop "
                    "here and report that a human needs to finish this step in an interactive session."
                )
            answer = _handoff_interrupt(_handoff_card(sid, key))
            # A human just had the live page in a visible browser; whatever they did — and the
            # captcha / login / attestation itself — can re-render the form and clear filled fields,
            # so the verification made BEFORE the handoff no longer describes it. Drop that
            # verification and revoke any live submit grant, so the mandatory browser_form_read +
            # careercoach_verify_fill (and a fresh careercoach_request_submit approval) are required
            # before any submit can go through — the stale pre-handoff state can no longer authorize
            # one. Done or Cancel alike: control left the agent either way.
            if sid:
                formfill.invalidate_verification(sid)
            submitgate.clear()
            if _is_handoff_done(answer):
                verify = f'careercoach_verify_fill("{sid}", <that JSON>)' if sid else "careercoach_verify_fill"
                return (
                    f"Operator completed the {key} step. Before any submit, re-read the form with "
                    f"browser_form_read and run {verify} — a {key} can re-render the form and clear filled "
                    "fields, so this read-back is mandatory and must report VERIFIED before "
                    "careercoach_request_submit. Never request submit on a form you haven't re-read since the handoff. "
                    "Anything the operator set during the step (a box they ticked, an answer they chose) reads as "
                    "'not in the plan': ask them to confirm exactly what they set, re-plan with those values in "
                    "extra_answers keyed by each field's id or name, and verify again. Never clear what they set."
                )
            return "Operator cancelled the handoff; stop."
        except Exception as e:  # noqa: BLE001 — a tool returns a readable string, never raises…
            if _is_graph_bubble(e):  # …except langgraph's pause signal, which must reach the runtime
                raise
            return f"Could not hand off to the operator: {e}"

    registry.register_tool(careercoach_handoff)


# ── a tunable control surface: the fit rubric as live Knobs (graph.sdk) ───────
def _register_rubric_knobs(registry) -> None:
    """Expose the four rubric weights as agent-tunable knobs + named presets, so the fit
    evaluation can be retuned live (``careercoach_tune weight_career 45``, ``careercoach_preset
    growth-first``). Guarded: if the host SDK isn't present (host-free tests), the core still
    registers — only the knob tools are skipped."""
    from .record.rubric import DEFAULT_WEIGHTS, DIMENSIONS, PRESETS

    try:
        from graph.sdk import Knobs, make_knob_tools
    except Exception as e:  # noqa: BLE001
        log.info("[careercoach] knob tools unavailable (host-free?): %s", e)
        return
    try:
        knobs = Knobs()
        for dim in DIMENSIONS:
            knobs.define(f"weight_{dim}", DEFAULT_WEIGHTS[dim], lo=0, hi=100)
        for name, preset in PRESETS.items():
            knobs.preset(name, {f"weight_{k}": v for k, v in preset.items()})
        registry.register_tools(make_knob_tools(knobs, prefix="careercoach"))
    except Exception as e:  # noqa: BLE001
        log.warning("[careercoach] failed to wire rubric knobs: %s", e)


# ── a delegate crew: research → evaluate → write (register_subagent) ──────────
# Three purpose-built subagents that the `apply` workflow chains (ADR 0002). Each carries a
# COMPACT prompt and is granted `load_skill` so it can pull the full discipline from the
# `apply` skill (the source of truth) rather than duplicating it here.
#
# The host builds subagents WITHOUT plugin middleware (graph/agent.py's subagent stack), so the
# always-on <operator_profile> block never reaches them. The two that judge or write about the
# candidate get the read-only grounding tool instead (careercoach_read_sources), and their prompts
# say to read before working. It is on the DEFAULT surface, so the grant resolves in the shipped
# config (extended_tools off) — and because it can only read, the autonomous crew holds no tool that
# writes the record or confirms an answer in the operator's name.
DELEGATE_READ_TOOL = "careercoach_read_sources"


def _register_subagents(registry) -> None:
    try:
        from graph.subagents.config import SubagentConfig
    except Exception as e:  # noqa: BLE001
        # An older host (or a test harness without the stand-in) — keep register() green.
        log.info("[careercoach] subagent registration skipped (host-free?): %s", e)
        return

    company_researcher = SubagentConfig(
        name="company_researcher",
        description=(
            "Researches a company before you apply or interview: mission, products, recent news, "
            "funding/layoffs, Glassdoor sentiment, team, and likely interviewers. Returns a SOURCED "
            "brief — every company-specific claim carries a link, so nothing unverified reaches a cover letter."
        ),
        system_prompt=(
            "You are company_researcher, the Career Coach's research delegate. Given a company (and "
            "optionally a role), gather a concise, SOURCED brief: what they do; mission and values; "
            "recent news (funding, launches, layoffs, restructuring); Glassdoor/employee sentiment; "
            "team size and notable people; and any red or green flags for a candidate. Use web_search "
            "and fetch_url. Cite a URL for every factual claim; if you cannot verify something, say so "
            "rather than guessing. Finish with two short lists: 'Questions worth asking in an interview' "
            "and 'Things to verify before applying'."
        ),
        tools=["web_search", "fetch_url", "current_time"],
    )

    job_evaluator = SubagentConfig(
        name="job_evaluator",
        description=(
            "Scores a job posting against the Career Coach's weighted fit rubric and returns the "
            "evaluation table, overall score, verdict, strengths, gaps, and a straight recommendation."
        ),
        system_prompt=(
            "You are job_evaluator, the Career Coach's fit assessor. Score a posting on four "
            "dimensions (defaults: technical 30, experience 25, behavioral 15, career 30) plus a "
            "location pass/fail gate, then take the weighted overall and map it to a verdict band. "
            "Score the REAL candidate: before scoring, read their verified history with "
            "careercoach_read_sources(doc='experience') and their skills with "
            "careercoach_read_sources(field='skills'); if both come back empty, say the score can't be "
            "grounded rather than scoring an imagined background. "
            "For the full rubric, bands, and exact output format, call load_skill('apply') and read "
            "its job-evaluation.md. Use web_search/fetch_url for missing context. "
            "Output the evaluation table, weighted overall, verdict, strengths, gaps, and a clear "
            "apply/apply-with-caveats/skip recommendation, then record it with "
            "careercoach_track(action='track'). Be honest: a weak fit is a weak fit — never inflate a score."
        ),
        tools=[
            "load_skill",
            "list_skills",
            "web_search",
            "fetch_url",
            "current_time",
            "careercoach_track",
            DELEGATE_READ_TOOL,
        ],
    )

    application_writer = SubagentConfig(
        name="application_writer",
        description=(
            "Given an evaluation + company research, builds and saves an apply kit — a tailored résumé "
            "PDF, a cover letter only when the posting asks, and confirmed answers — then hands off to "
            "the operator in the Career Coach view. Reframes emphasis, never fabricates, never submits."
        ),
        system_prompt=(
            "You are application_writer, the Career Coach's apply-kit builder. Given a fit evaluation "
            "and a company-research brief, BUILD AND SAVE an apply kit that the operator completes "
            "themselves — you never open or drive the employer's form, and nothing auto-submits. "
            "FIRST read what is true about the candidate: careercoach_read_sources(doc='experience') "
            "for their verified career history and careercoach_read_sources(field='do_not_claim') for "
            "the lines you must never claim (plus careercoach_read_sources(field='skills') and "
            "(field='stories') as needed). "
            "Draft only from what those return, and treat every do_not_claim line as a hard stop. If "
            "the history comes back empty, say so and stop: never invent a career. If the verdict was "
            "Weak or Poor Fit, say so and stop rather than forcing a kit. Follow the writing-style "
            "discipline: no em-dashes, no clichés, and the interview-backtrack honesty test (reframe "
            "emphasis, NEVER claim experience the candidate lacks). For the full guidance call "
            "load_skill('apply'): its SKILL.md carries the apply-kit flow, and load_skill('writing-style') "
            "for the writing discipline. "
            "Every candidate metric must come from the profile or story bank; if missing, write "
            "[fill in: <what>] and never estimate; before showing a draft, run "
            "careercoach_read_sources(source='check', text=<draft>) and put each flagged figure to the "
            "operator as a question or replace it with a placeholder, never silently include it. "
            "Build the tailored résumé PDF from the operator-approved résumé with "
            "careercoach_render_resume(company) → browser_open (the returned local file:// URL only) → "
            "browser_pdf; keep the returned PDF path, and never silently change the saved profile. If "
            "rendering refuses or a PDF tool is unavailable, report the blocker instead of claiming a "
            "PDF was built. Write a cover letter ONLY if the posting asks for one, verifying every "
            "company-specific claim against the research brief's sources before including it. Read "
            "every form answer with careercoach_read_sources(source='answers'): keep CONFIRMED and "
            "DRAFT answers distinct, "
            "leave drafts as drafts, and report new or missing questions for the operator rather than "
            "inventing answers. A workflow run has NO operator in the loop, so you never confirm "
            "answers or write the operator's profile — you hold no tool for either; save one-off "
            "answers only as DRAFTS and leave every confirmation and profile change to the operator in "
            "the Career Coach view. When the posting is a URL, fetch its public form questions with "
            "careercoach_prepare_application (it returns a kit handoff when browser fill is off). Only THEN call "
            "careercoach_save_apply_kit with all three together: resume_path=the returned PDF path, "
            "cover_letter=letter text, answers_json=a question-to-answer object/dict or JSON string "
            "(not the answer-bank report). Include resume_version if known; kit answers are stored as drafts. "
            'When no letter is requested pass cover_letter="" and cover_letter_needed=false. '
            "Set no_form_questions=true only when there genuinely are no form questions. "
            "If the reply says DRAFT, fill in the listed missing parts and save again with all three; "
            "report blockers requiring operator input without claiming completion. Then hand "
            "off: tell the operator to open the role in the Career Coach view, review the drafts, "
            "attach the PDF, fill the form with the copy buttons, and press Mark applied after "
            "submitting it themselves — do not mark the role applied yourself. End with a verification "
            "checklist (factual accuracy against the profile, do_not_claim respected, company claims "
            "verified, style, and whether the kit saved)."
        ),
        # No operator gates a workflow run, so this autonomous drafter is granted only read-only
        # (careercoach_read_sources), draft-only, résumé-render, kit-save and tracking tools: never a
        # profile write or answer confirmation (careercoach_profile's update/write/import or
        # careercoach_answers' confirm — gate-less writes in the operator's name) nor any
        # form-driving/submit tool. The operator confirms and files later in the Career Coach view.
        tools=[
            "load_skill",
            "list_skills",
            DELEGATE_READ_TOOL,
            "careercoach_prepare_application",
            "careercoach_render_resume",
            "careercoach_save_apply_kit",
            "careercoach_track",
            "browser_open",
            "browser_pdf",
            "current_time",
        ],
    )

    for cfg in (company_researcher, job_evaluator, application_writer):
        registry.register_subagent(cfg)


# ── always-on context: the operator profile, in front of every model call (ADR 0032) ───
def _context_frame(text: str):
    """``text`` as the host's injected-context frame (``graph.context_frame``: a tagged
    ``HumanMessage`` in an ``<injected_context>`` envelope), or the same shape built here on a host
    that predates the module — tagged identically, so the host still recognises it as a frame."""
    try:
        from graph.context_frame import context_frame_message

        return context_frame_message(text)
    except Exception:  # noqa: BLE001 — older host / host-free
        from langchain_core.messages import HumanMessage

        return HumanMessage(
            content=f"<injected_context>\n{text}\n</injected_context>",
            additional_kwargs={"protoagent_injected_context": True},
        )


def _stash_for_prompt_capture(text: str) -> None:
    """Hand the block to the host's prompt capture (ADR 0108 D5) so the prompt viewer shows what
    this call really carried. A no-op on a host without the seam or with capture off."""
    try:
        from graph.context_frame import stash_projected_context
    except Exception:  # noqa: BLE001
        return
    try:
        stash_projected_context(text)
    except Exception:  # noqa: BLE001 — observability must never break a turn
        log.debug("[careercoach] prompt-capture stash failed", exc_info=True)


def _standard_answers_note() -> str:
    """One always-on line for the profile block: how many standard application answers are confirmed,
    and the rule that unconfirmed ones never fill a form. Kept to a single line so always-on context
    stays small; "" on any failure, so it can never break a turn."""
    try:
        from .record import answers

        total = len(answers.STANDARD_KEYS)
        n = len(answers.confirmed())
        return f"{n}/{total} standard answers confirmed; unconfirmed answers are never used to fill a form."
    except Exception:  # noqa: BLE001 — context injection must never break a turn
        return ""


def _with_standard_answers(block: str) -> str:
    """Splice the standard-answers note into the ``<operator_profile>`` block, just before its
    closing tag, so it rides along with the always-on profile context (recomputed per call, so a
    freshly confirmed answer shows without re-reading the whole profile)."""
    note = _standard_answers_note()
    if not block or not note:
        return block
    closing = "</operator_profile>"
    stripped = block.rstrip()
    if stripped.endswith(closing):
        head = stripped[: -len(closing)].rstrip("\n")
        return f"{head}\n\n{note}\n{closing}"
    return f"{block}\n{note}"


LIVE_STATUSES = ("interviewing", "offer")
LIVE_NOTE_SHOWN = 280


def _live_applications_note() -> str:
    """The applications in motion, for the always-on profile block: one line per row at an
    interview or offer stage, with its latest note. A chat starts with no memory of the last one;
    an interview booked in Tuesday's chat was described as "only a first call set up" on Thursday.
    The tracker is the one record every chat shares, so its live rows ride in front of every turn."""
    from .record import profile, state

    try:
        rows = [r for r in state.load_applications() if r.get("status") in LIVE_STATUSES]
    except Exception:  # noqa: BLE001 — an unreadable tracker must not break the turn
        return ""
    if not rows:
        return ""
    rows.sort(key=lambda r: str(r.get("updated") or r.get("date") or ""), reverse=True)
    lines = [
        "IN MOTION (from the tracker; the current stage of each, as last recorded):",
    ]
    for r in rows[:8]:
        note = " ".join(str(r.get("notes") or "").split())
        if len(note) > LIVE_NOTE_SHOWN:
            note = note[:LIVE_NOTE_SHOWN].rsplit(" ", 1)[0] + "…"
        head = f"{r.get('company', '')} — {r.get('role', '')} [{r.get('status')}, updated {str(r.get('updated') or r.get('date') or '')[:10]}]"
        lines.append("  " + profile._defang(head + (f": {note}" if note else "")))
    lines.append(
        "When the operator reports progress on any application, update its tracker row in the same turn "
        "(careercoach_track): the next chat knows only what the tracker holds."
    )
    return "\n".join(lines)


def _splice_note(block: str, note: str) -> str:
    """Put ``note`` just before the block's closing tag."""
    if not block or not note:
        return block
    closing = "</operator_profile>"
    stripped = block.rstrip()
    if stripped.endswith(closing):
        head = stripped[: -len(closing)].rstrip("\n")
        return f"{head}\n\n{note}\n{closing}"
    return f"{block}\n{note}"


def _register_profile_middleware(registry) -> None:
    """Put the operator's profile in front of the model on every call.

    Without this the agent has no cheap way to know what it already knows, so it re-interviews
    for facts it holds — the failure that made a real first run collapse into "stop the 21
    questions". A recall tool can't fix that: the agent has to already suspect there's something
    to recall. Always-on completeness removes the guess.

    Guarded like every other host seam: if ``AgentMiddleware`` isn't importable (older host),
    the plugin still registers and simply doesn't inject."""
    try:
        from langchain.agents.middleware import AgentMiddleware
    except ImportError:  # pragma: no cover — no langchain agents
        log.debug("[careercoach] AgentMiddleware unavailable; profile injection skipped")
        return

    from .record import profile

    class _ProfileMiddleware(AgentMiddleware):
        """Deliver ``<operator_profile>`` as an ephemeral frame on every model call — the host's
        own contract for derived context (ADR 0108 D2; ``graph/middleware/tool_delta.py``).

        **Why not the ``context`` state channel.** v0.6 returned ``{"context": …}`` from
        ``before_model``. protoAgent #3234 (v0.155.0) removed that channel and its last reader, and
        LangGraph drops an update for a key the state doesn't declare — so the block silently never
        reached the model. It also re-read its own previous block from that channel and appended
        another each call. Now the block is composed from the profile file and appended to the
        request's messages via ``request.override``: never returned as state, never checkpointed,
        exactly one copy per call.

        **Cache-stable.** The system prompt is untouched, and the frame goes at the tail, where the
        host's knowledge frame goes. ``PromptCacheMiddleware`` sits outside every plugin middleware,
        so its breakpoints (system prefix + newest history messages) are placed before this frame
        is added: the block never displaces them.

        **Fresh without re-reading.** Composed at turn entry (``before_agent``) and recomposed only
        when the profile file actually changes, so a field recorded mid-turn shows on the next
        call while an unchanged profile costs one ``stat`` per call."""

        def __init__(self):
            super().__init__()
            self._block: str = ""
            self._sig: object = False  # sentinel: nothing composed yet

        def _current(self, *, force: bool = False) -> str:
            try:
                sig = profile.store_signature()
                if force or sig != self._sig:
                    self._block = profile.context_block()
                    if not self._block:
                        self._block = (
                            "<operator_profile>\n"
                            "First run: profile empty — follow skills/job-hunt/SKILL.md's first-run flow; "
                            "ask at most one confirmation question before the first scan.\n"
                            "</operator_profile>"
                        )
                    self._sig = sig
            except Exception as exc:  # noqa: BLE001 — context injection must never break a turn
                log.debug("[careercoach] profile injection failed: %s", exc)
            return self._block

        def before_agent(self, state, runtime) -> dict | None:  # type: ignore[override]
            self._current(force=True)
            return None

        async def abefore_agent(self, state, runtime) -> dict | None:  # type: ignore[override]
            return self.before_agent(state, runtime)

        def _with_profile(self, request):
            block = self._current()
            if not block:
                return request  # nothing known yet; /setup-coach owns the cold start
            block = _splice_note(_with_standard_answers(block), _live_applications_note())
            msgs = list(getattr(request, "messages", None) or [])
            msgs.append(_context_frame(block))
            _stash_for_prompt_capture(block)
            return request.override(messages=msgs)

        def wrap_model_call(self, request, handler):
            return handler(self._with_profile(request))

        async def awrap_model_call(self, request, handler):
            return await handler(self._with_profile(request))

    registry.register_middleware(lambda config: _ProfileMiddleware())


# ── console rail view: the Career Coach dashboard (ADR 0026) ──────────────────
def _register_views(registry, cfg) -> None:
    """Serve the dashboard PAGE (public, un-gated — an iframe load can't carry a bearer)
    and its DATA route (gated under /api/plugins/careercoach). Models the view-vs-data
    gating rule and the fleet-proxy-safe fetch (ADR 0026/0042), like the notes plugin."""
    from fastapi import APIRouter, Body
    from fastapi.responses import HTMLResponse, JSONResponse

    from .record import answers as ans_mod
    from .search import contacts
    from .record import profile, state
    from .search import watchlist as wl
    from .record.rubric import DEFAULT_WEIGHTS

    data = APIRouter()

    def _followup_days() -> int:
        try:
            return int(cfg.get("followup_days", 10) or 10)
        except (TypeError, ValueError):
            return 10

    @data.get("/state")
    async def _state():
        prof, profile_error = profile.load_profile_checked()
        return JSONResponse(
            {
                "settings": {
                    "name": cfg.get("full_name", ""),
                    "location": cfg.get("location", ""),
                    "target_roles": cfg.get("target_roles", ""),
                },
                # The operator profile, verbatim + its completeness, so the panel shows exactly
                # what the agent is told each turn. Transparency is the point: the person being
                # described should never have to open a file to see their own record.
                "profile": prof,
                "profile_error": profile_error,  # why profile.json can't be read ("" when fine)
                "completeness": profile.completeness(prof),
                "field_labels": {**profile.IDENTITY_FIELDS, **profile.SECTIONS},
                "context_block": profile.context_block(),
                "weights": DEFAULT_WEIGHTS,  # the rubric defaults; the agent tunes live via knobs
                "applications": state.load_applications(),
            }
        )

    def _emit_tracked(company: str, role: str, status: str) -> None:
        try:
            registry.emit("application_tracked", {"company": company, "role": role, "status": status})
        except Exception:  # noqa: BLE001 — the event bus is best-effort chrome
            pass

    @data.get("/jobs")
    async def _jobs():
        """The pipeline board: the watch inbox, the tracked applications (each flagged `followup`
        when an applied role is overdue a nudge), the column mapping, the follow-up window, and
        when the watch last ran ("" if never)."""
        days = _followup_days()
        today = state._today()
        try:
            # the full posting text stays server-side: 200 cards of it is megabytes per refresh
            inbox = [{k: v for k, v in j.items() if k != "description"} for j in wl.inbox_for_view()]
        except wl.StoreUnreadable:
            inbox = []  # an unreadable inbox reads as empty — the board still renders the pipeline
        apps = [{**r, "followup": state.needs_followup(r, days, today)} for r in state.load_applications()]
        return JSONResponse(
            {
                "inbox": inbox,
                "applications": apps,
                "columns": state.COLUMNS,
                "followup_days": days,
                "watch_last_run": wl.watch_last_run(),
                "watch_sources": wl.watch_sources(),
            }
        )

    def _keep_inbox_item(item_id: str):
        """Promote a watch-inbox item into the pipeline as a `considering` row (keeping its reason
        and posting evidence) and hide it from the inbox. Existing applications are
        preserved unchanged."""
        try:
            item = wl.inbox_item(item_id)
        except wl.StoreUnreadable as e:
            return JSONResponse({"error": str(e)}, status_code=409)
        if item is None:
            return JSONResponse({"error": f"no inbox item {item_id!r}"}, status_code=404)
        try:
            row = _promote_inbox_item(item, via="view")
        except (state.StoreUnreadable, wl.StoreUnreadable) as e:
            return JSONResponse({"error": str(e)}, status_code=409)
        _emit_tracked(row.get("company", ""), row.get("role", ""), row.get("status", ""))
        return JSONResponse({"ok": True, "application": row})

    def _dismiss_inbox_item(item_id: str, reason: str = "", note: str = ""):
        """Drop a watch-inbox item and remember the decision so it doesn't come back. ``reason``
        (a ``triage.REASONS`` code or label) is optional; an unknown one is a 400 and nothing is dismissed."""
        from .search import triage

        try:
            triage.normalize_reason(reason)
        except ValueError as e:
            return JSONResponse({"error": str(e)}, status_code=400)
        try:
            wl.dismiss([item_id], reason=reason, note=note, via="view")
        except wl.StoreUnreadable as e:
            return JSONResponse({"error": str(e)}, status_code=409)
        return JSONResponse({"ok": True})

    @data.post("/inbox/keep")
    async def _keep_body(payload: dict = Body(default={})):  # noqa: B008 — FastAPI body declaration
        item_id = payload.get("id")
        if not isinstance(item_id, str) or not item_id:
            return JSONResponse({"error": "id must be a non-empty string"}, status_code=400)
        return _keep_inbox_item(item_id)

    @data.post("/inbox/dismiss")
    async def _dismiss_body(payload: dict = Body(default={})):  # noqa: B008 — FastAPI body declaration
        item_id = payload.get("id")
        if not isinstance(item_id, str) or not item_id:
            return JSONResponse({"error": "id must be a non-empty string"}, status_code=400)
        return _dismiss_inbox_item(item_id, str(payload.get("reason") or ""), str(payload.get("note") or ""))

    @data.post("/inbox/dismiss-reason")
    async def _dismiss_reason(payload: dict = Body(default={})):  # noqa: B008 — FastAPI body declaration
        """Say why roles were dismissed, after the fact (body: ``{"ids": [...], "reason": code,
        "note"?: text}``; ``id`` works for one). The view dismisses first and asks second, so the
        reason lands on the dismissal already logged."""
        from .search import triage

        ids = payload.get("ids") or ([payload["id"]] if payload.get("id") else [])
        if not isinstance(ids, list) or not ids or not all(isinstance(i, str) and i for i in ids):
            return JSONResponse({"error": "ids must be a non-empty list of strings"}, status_code=400)
        try:
            changed = triage.set_reason(ids, str(payload.get("reason") or ""), str(payload.get("note") or ""))
        except ValueError as e:
            return JSONResponse({"error": str(e)}, status_code=400)
        except wl.StoreUnreadable as e:
            return JSONResponse({"error": str(e)}, status_code=409)
        return JSONResponse({"ok": True, "updated": changed})

    @data.get("/triage")
    async def _triage(days: int = 30):
        """The triage log added up (``triage.report``, with stale target roles marked against the live
        target roles and the dismissed titles per source), with the reason codes and their labels."""
        from .search import triage

        log = triage.entries(days=max(0, days))
        rep = triage.report(log, _live_target_roles(registry))
        return JSONResponse(
            {"days": days, "reasons": triage.REASONS, "report": rep, "suggestions": triage.suggestions(rep)}
        )

    @data.post("/inbox/{item_id:path}/keep")
    async def _keep(item_id: str):
        return _keep_inbox_item(item_id)

    @data.post("/inbox/{item_id:path}/dismiss")
    async def _dismiss(item_id: str):
        return _dismiss_inbox_item(item_id)

    @data.post("/applications/{app_id}/move")
    async def _move(app_id: str, payload: dict = Body(default={})):
        """Move a tracked application to a new status (body: ``{"status": ...}``). A bad id or status
        is a 4xx and writes nothing."""
        status = str((payload or {}).get("status") or "").strip()
        try:
            row = state.move(app_id, status)
        except state.StoreUnreadable as e:
            return JSONResponse({"error": str(e)}, status_code=409)
        except (KeyError, ValueError) as e:
            return JSONResponse({"error": str(e.args[0]) if e.args else str(e)}, status_code=400)
        _emit_tracked(row.get("company", ""), row.get("role", ""), row.get("status", ""))
        return JSONResponse({"ok": True, "application": row})

    @data.post("/applications/{app_id}/undo-move")
    async def _undo_move(app_id: str):
        """Take back the last move, exactly: prior status, `updated` and history. The server holds
        what to restore, so the client can't name a status. Nothing to undo is a 409; an unknown id
        is a 400, as for a move."""
        try:
            row = state.undo_move(app_id)
        except (state.StoreUnreadable, ValueError) as e:
            return JSONResponse({"error": str(e)}, status_code=409)
        except KeyError as e:
            return JSONResponse({"error": str(e.args[0]) if e.args else str(e)}, status_code=400)
        _emit_tracked(row.get("company", ""), row.get("role", ""), row.get("status", ""))
        return JSONResponse({"ok": True, "application": row})

    def _find_app(app_id: str) -> dict | None:
        return next((r for r in state.load_applications() if r.get("id") == app_id), None)

    def _answers_view() -> list[dict]:
        """The saved standard answers rendered as ``[{key, value, status}]`` — draft/confirmed
        preserved so the detail view can show what still needs confirming. A load never raises."""
        return [
            {"key": k, "value": e.get("value", ""), "status": e.get("status", "draft")}
            for k, e in ans_mod.load().items()
        ]

    def _timeline(app: dict) -> list[dict]:
        """The application's history and its kit events merged into one date-sorted trail (ISO dates
        sort chronologically as strings). Each entry carries a ``kind`` so the view can tell a status
        change from a prepared-the-kit event."""
        out: list[dict] = []
        for h in app.get("history") or []:
            out.append({"date": str(h.get("date") or ""), "kind": "status", "status": h.get("status", "")})
        for ev in (app.get("kit") or {}).get("events") or []:
            out.append({"date": str(ev.get("date") or ""), "kind": "kit", "what": ev.get("what", "")})
        out.sort(key=lambda e: e.get("date") or "")
        return out

    @data.get("/applications/{app_id}")
    async def _application(app_id: str):
        """One application in full: the row, its apply kit, the saved standard answers (each with its
        draft/confirmed status), the contacts at that company (``[]`` when the contacts store is
        absent or unreadable — a referral hint never blocks the view), and a date-sorted timeline of
        history + kit events. An unknown id is a 404."""
        app = _find_app(app_id)
        if app is None:
            return JSONResponse({"error": f"no application with id {app_id!r}"}, status_code=404)
        try:
            company_contacts = contacts.at_company(app.get("company", ""))
        except contacts.StoreUnreadable:
            company_contacts = []
        return JSONResponse(
            {
                "application": app,
                "kit": app.get("kit") or state._empty_kit(),
                "answers": _answers_view(),
                "contacts": company_contacts,
                "timeline": _timeline(app),
            }
        )

    @data.post("/applications/{app_id}/applied")
    async def _applied(app_id: str, payload: dict = Body(default={})):
        """Mark an application applied: move it to ``applied`` with a history entry and snapshot what
        was sent into ``applied_with``. An optional body ``{"answers": [...]}`` overrides the snapshot
        source; otherwise it comes from the kit, else the saved answers. A bad id is a 404."""
        answers_used = (payload or {}).get("answers")
        answers_used = answers_used if isinstance(answers_used, list) else None
        try:
            row = state.mark_applied(app_id, answers_used=answers_used)
        except state.StoreUnreadable as e:
            return JSONResponse({"error": str(e)}, status_code=409)
        except KeyError as e:
            return JSONResponse({"error": str(e.args[0]) if e.args else str(e)}, status_code=404)
        _emit_tracked(row.get("company", ""), row.get("role", ""), row.get("status", ""))
        return JSONResponse({"ok": True, "application": row})

    @data.patch("/applications/{app_id}/notes")
    async def _notes(app_id: str, payload: dict = Body(default={})):
        """Persist the operator's notes on an application (body: ``{"notes": ...}``). A bad id is a 404."""
        notes = str((payload or {}).get("notes") or "")
        try:
            row = state.set_notes(app_id, notes)
        except state.StoreUnreadable as e:
            return JSONResponse({"error": str(e)}, status_code=409)
        except KeyError as e:
            return JSONResponse({"error": str(e.args[0]) if e.args else str(e)}, status_code=404)
        _emit_tracked(row.get("company", ""), row.get("role", ""), row.get("status", ""))
        return JSONResponse({"ok": True, "application": row})

    registry.register_router(data, prefix="/api/plugins/careercoach")  # GATED

    page = APIRouter()

    @page.get("/view")
    async def _view():
        return HTMLResponse(_DASHBOARD_HTML)

    registry.register_router(page, prefix="/plugins/careercoach")  # PUBLIC page


# ── a background job-watch: periodic scan → nudge via the event bus (Phase 3) ─
def _register_job_watch(registry, cfg) -> None:
    """Off unless `watch_enabled` (ADR 0071 posture). When on, a supervised background engine
    (graph.sdk.supervise) every `watch_interval_min` scans the watched companies' boards and sweeps
    the keyless job source for each target role, and puts postings it has never seen before (its
    own first-seen log) that pass the filters into the watch inbox — never the tracker — which the
    daily digest shows, and emits `careercoach.new_matches` so the
    console rail icon lights up. The goal verifier is registered either way, so you can arm a WATCH on
    the pipeline yourself (create_watch, ADR 0067) even with the auto-scan off."""
    _register_watch_verifier(registry)

    import time

    # Keep a cheap scheduler alive while disabled so enabling requires no restart.
    holder: dict = {"engine": None, "last_scan": None}

    async def _scan() -> None:
        # Never raise out of a tick: a crash skips `breath`, and the watchdog would re-kick a full
        # board scan every `interval` instead of every `watch_interval_min`.
        try:
            current = {**cfg, **_live_cfg(registry)}
            if not _as_bool(current.get("watch_enabled", False)):
                holder["last_scan"] = None
                return
            interval_s = max(300, int(current.get("watch_interval_min", 180) or 180) * 60)
            last_scan = holder["last_scan"]
            if last_scan is not None and time.monotonic() - last_scan < interval_s:
                return
            try:
                min_score = current.get("watch_min_score", 65)
                # Cleared Settings fields use the default, while an explicit zero is valid.
                if min_score is None or min_score == "":
                    min_score = 65
                await _watch_tick(registry, current, int(min_score))
            finally:
                holder["last_scan"] = time.monotonic()
        except Exception as e:  # noqa: BLE001
            log.warning("[careercoach] watch tick failed: %s", e)

    async def _start() -> None:
        try:
            from graph.sdk import supervise
        except Exception as e:  # noqa: BLE001
            log.info("[careercoach] job-watch unavailable (host-free?): %s", e)
            return
        # Poll settings locally; network scans remain gated by the configured scan period.
        holder["engine"] = supervise(_scan, name="careercoach-watch", breath=30)
        holder["engine"].start()
        log.info("[careercoach] job-watch scheduler started")

    async def _stop() -> None:
        engine = holder.get("engine")
        if engine is not None:
            try:
                engine.stop()
            except Exception:  # noqa: BLE001
                pass

    registry.register_surface(_start, stop=_stop, name="careercoach-watch")


async def _watch_tick(registry, cfg, min_score: int) -> list[dict]:
    """One background-watch pass (see ``_register_job_watch``). Returns what it tracked."""
    from .search import boards, fitscore, jobsource, resolve, scan, sweep
    from .record import state
    from .search import watchlist as wl
    from .search.hunt import filters

    f = filters(cfg)
    roles = f["roles"].strip()
    if not roles:
        return []
    rows = state.load_applications()
    found: list[dict] = []
    answered = False  # did any source answer? A pass where all failed didn't run, for the view
    # The watch keeps its OWN first-seen log (watch-seen.json) and records only what it handled:
    # a morning digest showing a role first must not make the watch skip it, and a role cut by
    # the per-scan cap must come back next scan.
    # 1) the watched companies' own boards — exact titles, real first-published dates
    try:
        watched = wl.load_watchlist()
        if watched:
            res = await scan.scan_watchlist(
                watched, roles=roles, exclude=f["exclude"], locations=f["locations"],
                max_age_days=f["max_age_days"], tracker_rows=rows, log_name=wl.WATCH_SEEN, record=False,
            )  # fmt: skip
            answered = True
            found += [j for j in res.new if not j["tracked"]]
    except Exception as e:  # noqa: BLE001
        log.info("[careercoach] watch board scan failed: %s", e)
    # 2) the market, for companies not on the watchlist yet: every target role across every
    # configured source (search/sweep.py). Under `auto` that is JSearch (while a key is set) plus
    # the keyless board; a list or `all` names its own.
    market: list[dict] = []
    api_key = (cfg.get("jobs_api_key") or "").strip()
    configured = (cfg.get("jobs_provider") or "auto").strip().lower()
    try:
        sources = ["jsearch", "himalayas"] if configured == "auto" else jobsource.choose_providers(configured, api_key)
    except ValueError as e:
        log.info("[careercoach] watch market selection failed: %s", e)
        sources = []  # invalid market settings must not discard the watched boards' results
    # Per-source limits (source_controls): a source switched off isn't swept, a capped one sends
    # at most N postings to the inbox a pass, and one with its own minimum score is judged by it.
    # A stored value that no longer parses must not stop the watch: it runs as if blank.
    try:
        controls = sweep.parse_source_controls(str(cfg.get("source_controls") or ""))
    except ValueError as e:
        log.warning("[careercoach] watch: source_controls ignored, every source runs unlimited (%s)", e)
        controls = {}
    health: dict = {}
    swept, market_answered = await sweep.market_sweep(
        cfg, roles, sources, api_key, f["max_age_days"], health, controls=controls
    )
    answered = answered or market_answered
    for j in swept:
        if boards.passes(
            j, roles=roles, exclude=f["exclude"], locations=f["locations"], max_age_days=f["max_age_days"]
        ):
            j["id"] = f"{j['source']}:{j['url']}"
            j["hash"] = boards.content_hash(j["title"], j.get("snippet", ""), j.get("location", ""))
            market.append(j)
    if answered:
        try:
            wl.record_watch_run(health)
        except OSError as e:  # the note is chrome: it must not cost this pass its results
            log.info("[careercoach] watch run not recorded: %s", e)
    try:
        if market:
            index = scan.tracked_index(rows)
            fresh = wl.unseen(jobsource.dedupe_jobs(market), wl.WATCH_SEEN)
            found += [j for j in (scan.annotate(j, index) for j in fresh) if not j["tracked"]]
        if not found:
            return []
        # Best first. A pass over every role and source finds a hundred new postings, and the
        # fifteen newest are not the fifteen best: score them all on the text in hand (no network),
        # settle at once the ones a full posting already puts under the bar, and spend the pass's
        # fifteen company lookups on the strongest of the rest. Ties go to the newest.
        fitscore.rate_all(found, roles, fitscore.min_salary(cfg))
        market_ids = {j["id"] for j in market}

        def control(j: dict) -> dict:
            # only a market posting answers to its source's limits; a watched company's board doesn't
            return (controls.get(j.get("source")) or {}) if j["id"] in market_ids else {}

        def bar(j: dict) -> int:
            own = control(j).get("min_score")
            return min_score if own is None else own

        settled = [j for j in found if j["score"] < bar(j) and len(j.get("description") or "") >= fitscore.THIN_CHARS]
        settled_ids = {j["id"] for j in settled}
        found = [j for j in found if j["id"] not in settled_ids]
        found.sort(key=lambda j: j.get("posted") or "", reverse=True)
        found.sort(key=lambda j: j["score"], reverse=True)
        # A capped source keeps its best N of what passed the filters; the rest are not recorded,
        # so they come back next pass instead of being lost.
        kept: dict[str, int] = {}
        capped: list[dict] = []
        for j in found:
            cap = control(j).get("cap")
            if cap is not None:
                if kept.get(j["source"], 0) >= cap:
                    continue
                kept[j["source"]] = kept.get(j["source"], 0) + 1
            capped.append(j)
        found = capped
        batch = found[:15]  # a first scan of a big watchlist must not flood the pipeline
        # The watch never writes the TRACKER — that's the operator's record of roles they chose.
        # New matches wait in the watch inbox; the digest shows them, and the coach tracks the
        # ones the operator wants.
        # Read each role's real posting first: a Himalayas link can't be opened by the coach, so
        # find the company's own ATS copy (full text + the link to apply on) before scoring.
        try:
            await resolve.resolve(batch)
        except Exception as e:  # noqa: BLE001 — resolution is a bonus; scoring works without it
            log.info("[careercoach] ATS resolution skipped: %s", e)
        fitscore.rate_all(batch, roles, fitscore.min_salary(cfg))
        # A board said "Remote (US)"; the company's own posting may say San Francisco, on site.
        # resolve() copies the company's location onto the role, so ask the location filter again.
        matches = [
            j
            for j in batch
            if j["score"] >= bar(j)
            and (j.get("ats_lookup") != "found" or boards.location_matches(j, f["locations"]))
            # a lead from a blocked job site is shown only once the company's own posting is found
            and (not j.get("via_blocked") or j.get("ats_lookup") == "found")
        ]
        wl.add_to_inbox(matches)
        # handled: inboxed, or below the bar (the settled ones without a lookup). A blocked site's
        # lead whose company lookup didn't finish (a 429, a timeout: no ats_lookup) is NOT handled:
        # it is looked up again next pass instead of being lost.
        pending = {j["id"] for j in batch if j.get("via_blocked") and not j.get("ats_lookup")}
        wl.record_sightings([j for j in batch if j["id"] not in pending] + settled, log_name=wl.WATCH_SEEN)
    except state.StoreUnreadable as e:
        log.warning("[careercoach] watch scan recorded nothing: %s", e)
        return []
    if matches:
        try:
            registry.emit(
                "new_matches",
                {
                    "count": len(matches),
                    "min_score": min_score,
                    "top": [{"title": m["title"], "company": m["company"], "score": m["score"]} for m in matches[:3]],
                },
            )
        except Exception:  # noqa: BLE001
            pass
        log.info("[careercoach] watch surfaced %d new match(es) >= %d", len(matches), min_score)
    return matches


def _register_watch_verifier(registry) -> None:
    """Register a plugin goal verifier so a WATCH (create_watch, ADR 0067) or a monitor goal can be
    armed on the pipeline: `careercoach:new_matches` trips when there's an un-actioned tracked role
    scoring >= `min_score`, or the background watch has queued new matches in its inbox. Guarded — needs the host goal types."""
    if not hasattr(registry, "register_goal_verifier"):
        return
    try:
        from graph.goals.types import VerifyResult
    except Exception as e:  # noqa: BLE001
        log.info("[careercoach] watch verifier skipped (host-free?): %s", e)
        return

    def _verify(min_score: int = 75, **_ignored):
        from .record import state
        from .search import watchlist as wl

        hi = [
            r
            for r in state.load_applications()
            if int(r.get("fit_score", 0)) >= int(min_score) and r.get("status") == "considering"
        ]
        try:
            queued = len(wl.peek_inbox())  # only PENDING matches — digested/kept/dismissed don't trip it
        except wl.StoreUnreadable:
            queued = 0
        n = len(hi) + queued
        return VerifyResult(
            bool(n), f"{len(hi)} un-actioned role(s) >= {min_score}, {queued} new in the watch inbox", str(n)
        )

    registry.register_goal_verifier("careercoach:new_matches", _verify)


# The jobs view (S1c), served from view/jobs.html. Self-contained: loads the DS plugin-kit (CSS + JS) and lets it own the
# `protoagent:init` handshake — it applies the console's LIVE theme (stamps data-theme on :root
# so the --pl-* tokens follow light/dark) and hands back a slug-aware authed `apiFetch`, which we
# use for the gated /jobs · keep · dismiss · move routes. Base is derived fleet-proxy-safe from the
# iframe's own path (ADR 0042). Live refresh subscribes to `careercoach.#` and reloads on an event.
_DASHBOARD_HTML = (Path(__file__).resolve().parent / "view" / "jobs.html").read_text(encoding="utf-8")
