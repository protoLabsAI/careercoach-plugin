"""The triage log: every keep and dismiss is recorded with the card and, for a dismissal, why.

The operator asked for it on 2026-11-18, to tune the search from what they actually reject:
"a reason for dismissal so that we can track and adjust… a log and then periodic sweeps".
"""

from __future__ import annotations

import importlib

import pytest

from _plugin_testkit import FakeRegistry
from test_pipeline import client  # noqa: F401 — fixture


def card(jid, **over):
    base = {
        "id": jid,
        "company": "Acme",
        "title": "Frontend Engineer",
        "source": "himalayas",
        "location": "Remote (United States)",
        "comp": "USD 140,000–180,000",
        "url": f"https://example.com/jobs/{jid}",
        "posted": "2026-11-17T00:00:00+00:00",
        "hash": f"hash-{jid}",
        "score": 84,
        "reason": 'stack 9/10 · mid/senior · title ~ "Frontend Engineer" · pay $140K+',
    }
    return {**base, **over}


@pytest.fixture
def mods(plugin, iso, monkeypatch):
    monkeypatch.setenv("CAREERCOACH_DIR", str(iso / "cc"))

    class M:
        pass

    m = M()
    for name in ("triage", "watchlist"):
        setattr(m, name, importlib.import_module(f"{plugin.__name__}.search.{name}"))
    return m


@pytest.fixture
def track(plugin, iso, monkeypatch):
    monkeypatch.setenv("CAREERCOACH_DIR", str(iso / "cc"))
    reg = FakeRegistry({}, plugin_id="careercoach")
    plugin.register(reg)
    return next(t for t in reg.tools if t.name == "careercoach_track")


# ── the log ───────────────────────────────────────────────────────────────────
def test_a_dismissal_is_logged_with_the_card_and_the_reason(mods):
    wl, tr = mods.watchlist, mods.triage
    wl.add_to_inbox([card("a"), card("b", company="Jobgether", source="jsearch", score=70)])
    wl.dismiss(["a"], reason="location", note="  hybrid in Austin  ", via="view")
    wl.dismiss(["b"])
    a, b = tr.entries()
    assert a["action"] == "dismiss" and a["reason"] == "location" and a["note"] == "hybrid in Austin"
    assert (a["company"], a["title"], a["source"], a["score"], a["via"]) == (
        "Acme", "Frontend Engineer", "himalayas", 84, "view",
    )  # fmt: skip
    assert a["why_scored"].startswith("stack 9/10") and a["location"] == "Remote (United States)"
    assert "reason" not in b and b["company"] == "Jobgether"  # no reason given: still logged
    wl.dismiss(["a"], reason="pay")  # already dismissed: not logged twice
    assert len(tr.entries()) == 2 and tr.entries()[0]["reason"] == "location"


def test_a_reason_can_be_a_code_or_its_label_and_nothing_else(mods):
    tr = mods.triage
    assert tr.normalize_reason("wrong_role") == tr.normalize_reason("Wrong Role") == "wrong_role"
    assert tr.normalize_reason("Location doesn't work") == "location" and tr.normalize_reason("") == ""
    with pytest.raises(ValueError, match="wrong_role, level, stack"):
        tr.normalize_reason("vibes")
    assert set(tr.REASONS) == {
        "wrong_role", "level", "stack", "location", "pay", "company", "recruiter", "stale", "duplicate", "other",
    }  # fmt: skip


def test_a_reason_given_afterwards_lands_on_the_latest_dismissal(mods):
    """The view dismisses first and asks second."""
    wl, tr = mods.watchlist, mods.triage
    wl.add_to_inbox([card("a"), card("b"), card("c")])
    wl.dismiss(["a", "b", "c"])
    assert tr.set_reason(["a", "b"], "recruiter", "reposted by an agency") == 2
    by_id = {e["id"]: e for e in tr.entries()}
    assert by_id["a"]["reason"] == by_id["b"]["reason"] == "recruiter" and "reason" not in by_id["c"]
    assert by_id["a"]["note"] == "reposted by an agency"
    assert tr.set_reason(["nope"], "pay") == 0
    with pytest.raises(ValueError):
        tr.set_reason(["a"], "")
    with pytest.raises(ValueError):
        tr.set_reason(["a"], "vibes")


def test_the_log_never_blocks_a_decision_and_is_capped(mods, monkeypatch):
    wl, tr = mods.watchlist, mods.triage
    wl.add_to_inbox([card("a")])
    wl._path(tr.LOG).parent.mkdir(parents=True, exist_ok=True)
    wl._path(tr.LOG).write_text("{broken")
    wl.dismiss(["a"], reason="pay")  # an unreadable log: the dismissal still happens
    assert not [c for c in wl.inbox_for_view() if c["id"] == "a"] and tr.entries() == []
    wl._path(tr.LOG).unlink()
    monkeypatch.setattr(tr, "LOG_CAP", 3)
    tr.record("dismiss", [card(f"n{i}") for i in range(5)])
    assert [e["id"] for e in tr.entries()] == ["n2", "n3", "n4"]  # oldest dropped first
    assert tr.record("pass", [card("x")]) == 0 and tr.record("keep", []) == 0


# ── adding it up ──────────────────────────────────────────────────────────────
def _log(tr):
    rows = []

    def add(n, action, source, role, score, reason="", company="Acme"):
        for i in range(n):
            why = f'stack 3/3 · title ~ "{role}"'
            c = card(f"{source}-{role}-{action}-{reason}-{i}", source=source, score=score, reason=why, company=company)
            rows.append(tr._entry(action, c, reason, "", "view", "2026-11-18T10:00:00+00:00"))

    add(9, "keep", "himalayas", "Frontend Engineer", 92)
    add(6, "dismiss", "himalayas", "Frontend Engineer", 88, "location")
    add(1, "keep", "jsearch", "AI Engineer", 72)
    add(11, "dismiss", "jsearch", "AI Engineer", 70, "recruiter", company="Jobgether")
    add(4, "dismiss", "jsearch", "Design Engineer", 68)
    return rows


def test_the_report_adds_up_reasons_sources_roles_and_scores(mods):
    tr = mods.triage
    rep = tr.report(_log(tr))
    assert (rep["decisions"], rep["kept"], rep["dismissed"], rep["with_reason"]) == (31, 10, 21, 17)
    assert rep["by_source"]["jsearch"] == {"kept": 1, "dismissed": 15, "total": 16, "keep_rate": 0.06}
    assert rep["by_source"]["himalayas"]["keep_rate"] == 0.6
    assert rep["by_role"]["AI Engineer"]["total"] == 12 and rep["by_role"]["Frontend Engineer"]["kept"] == 9
    assert rep["by_score"]["65-79"]["total"] == 16 and rep["by_score"]["90-100"]["keep_rate"] == 1.0
    assert list(rep["reasons"]) == ["recruiter", "location"]
    assert rep["reasons"]["recruiter"]["sources"] == {"jsearch": 11}
    assert rep["reasons"]["recruiter"]["companies"] == {"Jobgether": 11}
    assert tr.report([])["decisions"] == 0 and tr.report([])["keep_rate"] == 0.0


def test_the_report_says_what_to_change_only_when_the_numbers_are_there(mods):
    tr = mods.triage
    tips = tr.suggestions(tr.report(_log(tr)))
    text = "\n".join(tips)
    # low means under half of what THIS operator keeps overall (32% here), and it says the cost
    assert "jsearch: you kept 1 of 16 (you keep 32% overall). Dropping it from Job source would lose those 1." in text
    assert "himalayas" not in text  # 60% kept is fine
    assert 'Target role "AI Engineer": you kept 1 of 12' in text
    assert "Roles scoring 65-79: you kept 1 of 16." in text and "including the 1 you kept" in text
    assert "Recruiter or reposted listing was the reason 11 times." in text and "Jobgether" in text
    assert "Location doesn't work was the reason 6 times. Check the Locations setting" in text
    assert tr.suggestions(tr.report(_log(tr)[:6])) == []  # six decisions say nothing yet
    out = tr.format_report(tr.report(_log(tr)), days=30)
    assert out.startswith("Triage over the last 30 days: 31 decisions, 10 kept, 21 dismissed (32% kept).")
    assert "nothing has been changed" in out and "- jsearch: 1 of 16 (6%)" in out
    assert "No triage decisions are logged yet" in tr.format_report(tr.report([]))


def test_a_picky_operator_is_not_told_every_source_is_failing(mods):
    """The first real log: 11% kept overall. Himalayas at 8% is this operator's normal, not a source to drop."""
    tr = mods.triage
    rows = []

    def add(n, action, source, score=85):
        for i in range(n):
            c = card(f"{source}-{action}-{i}", source=source, score=score, reason='title ~ "AI Engineer"')
            rows.append(tr._entry(action, c, "", "", "", "2026-11-18T10:00:00+00:00"))

    add(17, "keep", "himalayas")
    add(209, "dismiss", "himalayas")
    add(8, "keep", "jobicy")
    add(8, "dismiss", "jobicy")
    add(14, "dismiss", "greenhouse")
    text = "\n".join(tr.suggestions(tr.report(rows)))
    assert "himalayas" not in text and "jobicy" not in text
    assert "Watched companies on greenhouse: you kept 0 of 14" in text and "watchlist" in text
    assert "Job source" not in text  # a company board is tuned through the watchlist


# ── the routes and the tool ───────────────────────────────────────────────────
def test_the_dismiss_route_takes_a_reason_and_refuses_an_unknown_one(plugin, client):  # noqa: F811
    tc, _ = client
    wl = importlib.import_module(plugin.__name__ + ".search.watchlist")
    tr = importlib.import_module(plugin.__name__ + ".search.triage")
    wl.add_to_inbox([card("a"), card("b"), card("c")])
    bad = tc.post("/api/plugins/careercoach/inbox/dismiss", json={"id": "a", "reason": "vibes"})
    assert bad.status_code == 400 and "wrong_role" in bad.json()["error"]
    assert [c["id"] for c in wl.inbox_for_view()] and tr.entries() == []  # nothing dismissed
    assert tc.post("/api/plugins/careercoach/inbox/dismiss", json={"id": "a", "reason": "pay"}).json() == {"ok": True}
    assert tc.post("/api/plugins/careercoach/inbox/dismiss", json={"id": "b"}).status_code == 200  # reason optional
    later = tc.post(
        "/api/plugins/careercoach/inbox/dismiss-reason", json={"ids": ["b"], "reason": "Too junior or too senior"}
    )
    assert later.json() == {"ok": True, "updated": 1}
    assert (
        tc.post("/api/plugins/careercoach/inbox/dismiss-reason", json={"ids": [], "reason": "pay"}).status_code == 400
    )
    assert tc.post("/api/plugins/careercoach/inbox/dismiss-reason", json={"id": "b", "reason": "x"}).status_code == 400
    assert tc.post("/api/plugins/careercoach/inbox/keep", json={"id": "c"}).status_code == 200
    assert [(e["id"], e["action"], e.get("reason")) for e in tr.entries()] == [
        ("a", "dismiss", "pay"), ("b", "dismiss", "level"), ("c", "keep", None),
    ]  # fmt: skip
    body = tc.get("/api/plugins/careercoach/triage?days=30").json()
    assert body["report"]["decisions"] == 3 and body["reasons"]["pay"] == "Pay too low" and body["suggestions"] == []


def test_the_coach_can_log_a_reason_and_read_the_report(plugin, track):
    wl = importlib.import_module(plugin.__name__ + ".search.watchlist")
    tr = importlib.import_module(plugin.__name__ + ".search.triage")
    wl.add_to_inbox([card("a"), card("b", title="AI Engineer")])
    refused = track.invoke({"action": "dismiss", "inbox_id": "a", "reason": "vibes"})
    assert "unknown reason" in refused and "Nothing was dismissed" in refused and tr.entries() == []
    out = track.invoke({"action": "dismiss", "inbox_id": "a", "reason": "stack", "notes": "all Java"})
    assert "Dismissed Frontend Engineer @ Acme" in out and "Reason logged." in out
    (entry,) = tr.entries()
    assert (entry["reason"], entry["note"], entry["via"]) == ("stack", "all Java", "chat")
    track.invoke({"action": "keep", "inbox_id": "b"})
    report = track.invoke({"action": "triage_report"})
    assert "2 decisions, 1 kept, 1 dismissed" in report and "Wrong tech stack: 1" in report
    assert "triage_report" in track.invoke({"action": "nonsense"})


# ── stale target roles and dismissed titles per source (#156) ─────────────────
def _stale_log(tr):
    """A role the operator already removed ("Automation Engineer", 0 of 10) next to one still
    targeted ("AI Engineer", 0 of 10), against a healthy one that sets the overall keep rate."""
    rows = []

    def add(n, action, role, source="himalayas", title=None):
        for i in range(n):
            c = card(
                f"{role}-{action}-{source}-{title}-{i}", source=source, title=title or role, reason=f'title ~ "{role}"'
            )
            rows.append(tr._entry(action, c, "", "", "", "2026-11-18T10:00:00+00:00"))

    add(10, "keep", "Frontend Engineer")
    add(10, "dismiss", "Automation Engineer", source="jsearch", title="QA Automation Engineer")
    add(10, "dismiss", "AI Engineer", source="himalayas", title="Senior Java Engineer")
    return rows


def test_a_role_no_longer_targeted_is_marked_stale_and_not_suggested_for_removal(mods):
    tr = mods.triage
    rep = tr.report(_stale_log(tr), " frontend engineer , AI Engineer")
    assert rep["by_role"]["Automation Engineer"]["stale"] is True
    assert "stale" not in rep["by_role"]["AI Engineer"] and "stale" not in rep["by_role"]["Frontend Engineer"]
    text = "\n".join(tr.suggestions(rep))
    assert 'Target role "Automation Engineer"' not in text
    # still targeted and low: today's advice stands
    assert 'Target role "AI Engineer": you kept 0 of 10' in text and "removing it from your target roles" in text
    out = tr.format_report(rep, days=30)
    assert "- Automation Engineer: 0 of 10 (0%) (no longer a target role)" in out
    assert "- AI Engineer: 0 of 10 (0%)\n" in out and "- Frontend Engineer: 10 of 10 (100%)\n" in out


def test_without_target_roles_nothing_is_marked_stale(mods):
    tr = mods.triage
    for roles in (None, "", "  "):
        rep = tr.report(_stale_log(tr), roles)
        assert not any(r.get("stale") for r in rep["by_role"].values())
        assert 'Target role "Automation Engineer": you kept 0 of 10' in "\n".join(tr.suggestions(rep))
        assert "no longer a target role" not in tr.format_report(rep)
    assert tr.report(_stale_log(tr)) == tr.report(_stale_log(tr), "")


def test_the_report_lists_dismissed_titles_per_source_most_frequent_first_and_capped(mods):
    tr = mods.triage
    rows = []

    def add(n, action, source, title, sources=None):
        for i in range(n):
            c = card(f"{source}-{action}-{title}-{i}", source=source, title=title)
            if sources:
                c["sources"] = sources
            rows.append(tr._entry(action, c, "", "", "", "2026-11-18T10:00:00+00:00"))

    add(5, "dismiss", "jsearch", "Senior Java Engineer")
    add(2, "dismiss", "jsearch", "senior  java engineer")  # same title, other case and spacing
    add(3, "dismiss", "jsearch", "Data Analyst")
    add(4, "keep", "jsearch", "Frontend Engineer")  # kept titles are not listed
    for i in range(tr.TITLES_PER_SOURCE + 3):
        add(1, "dismiss", "himalayas", f"Role {i:02d}")
    add(1, "dismiss", "jobicy", "Sales Engineer", sources=["jobicy", "remoteok"])
    rep = tr.report(rows)
    titles = rep["dismissed_titles"]
    assert titles["jsearch"] == [{"title": "Senior Java Engineer", "count": 7}, {"title": "Data Analyst", "count": 3}]
    assert len(titles["himalayas"]) == tr.TITLES_PER_SOURCE
    assert titles["jobicy"] == titles["remoteok"] == [{"title": "Sales Engineer", "count": 1}]
    assert list(titles) == [s for s in rep["by_source"] if s in titles]  # the by_source order
    out = tr.format_report(rep)
    assert "- jsearch: 4 of 14 (29%)\n  dismissed: Senior Java Engineer 7, Data Analyst 3" in out
    assert "Role 12" not in out  # past the cap
    assert tr.report([])["dismissed_titles"] == {}


def test_the_tool_and_the_route_use_the_live_target_roles_and_list_dismissed_titles(plugin, iso, monkeypatch):
    monkeypatch.setenv("CAREERCOACH_DIR", str(iso / "cc"))
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    tr = importlib.import_module(plugin.__name__ + ".search.triage")
    wl = importlib.import_module(plugin.__name__ + ".search.watchlist")
    reg = FakeRegistry({"target_roles": "Frontend Engineer, AI Engineer"}, plugin_id="careercoach")
    plugin.register(reg)
    track = next(t for t in reg.tools if t.name == "careercoach_track")
    prefix, router = next((p, r) for p, r in reg.routers if p == "/api/plugins/careercoach")
    app = FastAPI()
    app.include_router(router, prefix=prefix)
    tc = TestClient(app)
    with wl._store._locked("triage"):
        wl._save(tr.LOG, [{**e, "at": tr._now()} for e in _stale_log(tr)])

    report = track.invoke({"action": "triage_report"})
    assert "Automation Engineer: 0 of 10 (0%) (no longer a target role)" in report
    assert 'Target role "Automation Engineer"' not in report and 'Target role "AI Engineer"' in report
    assert "dismissed: QA Automation Engineer 10" in report
    body = tc.get("/api/plugins/careercoach/triage?days=30").json()
    assert body["report"]["by_role"]["Automation Engineer"]["stale"] is True
    assert body["report"]["dismissed_titles"]["jsearch"] == [{"title": "QA Automation Engineer", "count": 10}]
    assert not any('Target role "Automation Engineer"' in s for s in body["suggestions"])

    # the setting changes live (a settings write): the next report reads the new roles
    reg.config["target_roles"] = "Automation Engineer"
    body = tc.get("/api/plugins/careercoach/triage?days=30").json()
    assert "stale" not in body["report"]["by_role"]["Automation Engineer"]
    assert body["report"]["by_role"]["AI Engineer"]["stale"] is True


def test_blank_target_roles_fall_back_to_the_confirmed_profile(plugin, iso, monkeypatch):
    """The same resolution the search uses (hunt.filters); an unreadable profile falls back to the setting."""
    monkeypatch.setenv("CAREERCOACH_DIR", str(iso / "cc"))
    init = importlib.import_module(plugin.__name__)
    profile = importlib.import_module(plugin.__name__ + ".record.profile")
    profile.save_profile({"identity": {"target_roles": "AI Engineer"}})
    assert init._live_target_roles(FakeRegistry({"target_roles": ""}, plugin_id="careercoach")) == "AI Engineer"
    setting = FakeRegistry({"target_roles": "Design Engineer"}, plugin_id="careercoach")
    assert init._live_target_roles(setting) == "Design Engineer"
    profile._path().write_text("{ torn")
    assert init._live_target_roles(FakeRegistry({"target_roles": ""}, plugin_id="careercoach")) == ""
