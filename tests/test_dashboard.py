"""Offline tests for the T06 dashboard aggregation and admin actions.

Everything here uses temp directories and synthetic ledger rows: no network,
no model provider, no credentials and no real container.
"""
import json
import os
import tempfile
import tomllib
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from relay import coordination, dashboard, ledger, route, web
from relay.dashboard import SHANGHAI
from relay.store import Store
from tests.test_core import seed, task


class DashboardTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        self.root = base / "state"
        self.conf = base / "conf"
        self.conf.mkdir()
        self.store = Store(self.root)

    def claim(self, run="run-a", task_name="A", ordinal=1, started=None):
        with self.store.tx() as db:
            sid = ledger.on_claim(db, run, task_name, ordinal)
            if started is not None:
                db.execute(
                    "UPDATE ledger_sessions SET started_at=?, recorded_at=? WHERE session_id=?",
                    (started, started, sid),
                )
        return sid

    # ---- empty state and schema contracts -----------------------------

    def test_empty_dashboard_is_safe(self):
        overview = dashboard.overview(self.root, self.conf)
        self.assertEqual(overview["schema"], "relay-dashboard-overview-v1")
        self.assertEqual(overview["default_executor"]["value"], "controller")
        self.assertIn("relay_selected", overview["default_executor"])
        self.assertEqual(overview["counts"]["human_decision"], 0)
        self.assertEqual(overview["counts"]["main_review"], 0)
        self.assertEqual(overview["counts"]["pending_judgment"], 0)

        page = dashboard.sessions_page(self.root)
        self.assertEqual(page["schema"], "relay-sessions-page-v1")
        self.assertEqual(page["total"], 0)
        self.assertEqual(page["pages"], 1)
        self.assertEqual(page["sessions"], [])
        self.assertEqual(page["days"], [])
        self.assertEqual(page["q"], "")
        with self.assertRaises(ValueError):
            dashboard.sessions_page(self.root, day="2026-13-99")

        todos = dashboard.todos(self.root, self.conf)
        self.assertEqual(todos["schema"], "relay-todos-v1")
        for key in ("main_review", "human_decision", "pending_judgment",
                    "pending_consent", "unknown_usage", "safety_blocked",
                    "suspected_misjudgment", "open_errors"):
            self.assertEqual(todos["counts"][key], 0)
        self.assertTrue(todos["no_auto_send"])
        self.assertEqual(set(todos["policy"]),
                         {"auto_review", "review_timeout", "task_cost_limit_micros"})

        quota = dashboard.quota_page(self.root, self.conf)
        self.assertEqual(quota["schema"], "relay-quota-page-v1")
        self.assertTrue(quota["statement_schema"]["statistics_only"])
        self.assertFalse(quota["statement_schema"]["grants_authorization"])
        self.assertEqual(quota["statement_schema"]["limit_change"], 0)
        self.assertFalse(quota["statement"]["present"])
        self.assertIsNone(quota["reconciliation"])
        self.assertTrue(quota["view"]["advisory"])

        exported = dashboard.export_view(self.root)
        self.assertTrue(exported["redacted"])
        self.assertEqual(exported["counts"]["sessions"], 0)

        reviewed = dashboard.review_html(self.root)
        self.assertEqual(reviewed["schema"], "relay-review-html-v1")
        self.assertIsInstance(reviewed["html"], str)

    # ---- policy: strict validation, 0600, defaults ---------------------

    def test_policy_roundtrip_validation_and_mode(self):
        view = dashboard.policy_view(self.conf)
        self.assertFalse(view["exists"])
        self.assertTrue(view["valid"])
        self.assertEqual(view["values"], dashboard.POLICY_DEFAULTS)
        required = {"review_timeout", "auto_review", "task_cost_limit_micros",
                    "price_input", "price_cached", "price_output"}
        self.assertEqual(set(view["defaults"]), required)
        self.assertEqual({field["key"] for field in view["fields"]}, required)

        saved = dashboard.save_policy(self.conf, {
            "review_timeout": 120,
            "auto_review": True,
            "task_cost_limit_micros": 2500000,
            "price_input": "1.5",
            "price_cached": "0.5",
            "price_output": "2",
        })
        self.assertTrue(saved["saved"])
        self.assertEqual(saved["values"]["review_timeout"], 120)
        self.assertTrue(saved["values"]["auto_review"])
        self.assertEqual(saved["values"]["price_input"], "1.5")
        path = self.conf / "policy.json"
        self.assertTrue(path.is_file())
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        raw = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(raw["price_output"], "2")

        for changes in (
            {"review_timeout": 0},
            {"review_timeout": 86401},
            {"review_timeout": True},
            {"auto_review": 1},
            {"task_cost_limit_micros": -1},
            {"price_input": "-1"},
            {"price_output": "NaN"},
            {"unexpected": 1},
        ):
            with self.assertRaises(ValueError):
                dashboard.save_policy(self.conf, changes)
        # Failed saves did not change the valid file.
        self.assertEqual(dashboard.read_policy(self.conf)["review_timeout"], 120)

        path.write_text("{broken", encoding="utf-8")
        broken = dashboard.policy_view(self.conf)
        self.assertFalse(broken["valid"])
        self.assertIsNotNone(broken["error"])
        self.assertEqual(broken["values"], dashboard.POLICY_DEFAULTS)
        with self.assertRaises(ValueError):
            dashboard.save_policy(self.conf, {"review_timeout": 60})

    # ---- sessions: search, day filter, pagination, detail, cross-id -----

    def test_sessions_search_day_pagination_and_detail(self):
        today = datetime.now(SHANGHAI).date()
        noon = datetime(today.year, today.month, today.day, 12, tzinfo=SHANGHAI)
        started = int(noon.timestamp()) * 10**9
        sid1 = self.claim("alpha-run", "build", 1, started)
        sid2 = self.claim("beta-run", "check", 1, int((noon - timedelta(days=1)).timestamp()) * 10**9)
        old = int(datetime(2020, 1, 1, 12, tzinfo=SHANGHAI).timestamp()) * 10**9
        sid3 = self.claim("gamma-run", "review", 1, old)

        req1 = self.store.ledger.begin_request(
            sid1, ordinal=1, at=started,
            meta={"model": "fake-model", "provider": "text"},
        )
        self.store.ledger.finish_request(
            req1, terminal="complete",
            usage={"input_tokens": 100, "total_tokens": 150,
                                    "cached_input_tokens": 0, "reasoning_tokens": 0,
                                    "verified": True},
        )
        err1 = self.store.ledger.record_error(
            sid1, req1, stage="validation", code="E_BAD_SCHEMA",
            message="bad schema field", action="fix the schema",
        )
        self.store.ledger.record_judgment(
            "judge-t06-1", session_id=sid1, result="thinking", passed=None,
            reason="等待平台判定",
        )
        with self.store.tx() as db:
            db.execute(
                "UPDATE ledger_sessions SET local_status='passed', platform_status='failed' WHERE session_id=?",
                (sid1,),
            )

        page = dashboard.sessions_page(self.root, q="alpha-run")
        self.assertEqual(page["total"], 1)
        self.assertEqual(page["sessions"][0]["session_id"], sid1)
        self.assertEqual(page["sessions"][0]["requests"], 1)
        self.assertEqual(page["sessions"][0]["models"], ["fake-model"])

        # Search also reaches request IDs and error text (id / error 联查).
        self.assertEqual(dashboard.sessions_page(self.root, q=req1)["total"], 1)
        self.assertEqual(dashboard.sessions_page(self.root, q="E_BAD_SCHEMA")["total"], 1)

        paged = dashboard.sessions_page(self.root, size=1)
        self.assertEqual(paged["total"], 3)
        self.assertEqual(paged["pages"], 3)
        self.assertEqual(paged["size"], 1)
        self.assertEqual(len(paged["sessions"]), 1)
        second = dashboard.sessions_page(self.root, size=1, page=2)
        self.assertEqual(len(second["sessions"]), 1)
        self.assertNotEqual(paged["sessions"][0]["session_id"], second["sessions"][0]["session_id"])
        clamped = dashboard.sessions_page(self.root, size=9999, page=0)
        self.assertEqual(clamped["size"], 100)
        self.assertEqual(clamped["page"], 1)

        day_page = dashboard.sessions_page(self.root, day=today.isoformat())
        self.assertEqual(day_page["total"], 1)
        self.assertEqual(day_page["sessions"][0]["session_id"], sid1)
        self.assertEqual(day_page["days"][0]["day"], today.isoformat())

        detail = dashboard.session_detail(self.root, sid1, conf=self.conf)
        self.assertTrue(detail["found"])
        self.assertEqual(detail["session"]["session_id"], sid1)
        self.assertEqual(len(detail["requests"]), 1)
        self.assertEqual(detail["requests"][0]["request_id"], req1)
        self.assertEqual(detail["usage"]["total_tokens"], 150)
        self.assertEqual(detail["cost"]["unknown_count"], 1)
        self.assertEqual(len(detail["errors"]), 1)
        self.assertEqual(detail["errors"][0]["error_id"], err1)
        self.assertTrue(any(row.get("kind") == "session_start" for row in detail["timeline"]))
        self.assertEqual(detail["judgment"]["result"], "thinking")

        # Any stable ID resolves to the same session detail.
        self.assertEqual(dashboard.session_detail(self.root, req1, conf=self.conf)["session"]["session_id"], sid1)
        self.assertEqual(dashboard.session_detail(self.root, err1, conf=self.conf)["session"]["session_id"], sid1)
        self.assertFalse(dashboard.session_detail(self.root, "ses-does-not-exist", conf=self.conf)["found"])

        # Setting a policy price turns the estimate from unknown into known.
        dashboard.save_policy(self.conf, {"price_input": "1", "price_output": "2"})
        priced = dashboard.session_detail(self.root, sid1, conf=self.conf)
        self.assertEqual(priced["cost"]["unknown_count"], 0)
        self.assertGreater(priced["cost"]["estimated_micros"], 0)

        with self.store.tx() as db:
            states = {row["session_id"]: row["state"] for row in
                      db.execute("SELECT session_id, state FROM ledger_sessions")}
        self.assertEqual(states[sid2], "running")
        self.assertEqual(states[sid3], "running")

    # ---- todos: main controller vs the real person, errors, judgment -----

    def test_todos_split_and_safety_classification(self):
        sid = self.claim("run-w", "A")
        with self.store.tx() as db:
            db.execute(
                """INSERT INTO jobs(run,name,spec,state,session,calls,tokens,tools,humans,
                   reason,question,answer,version) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("run-w", "A", "{}", "waiting", 1, 0, 0, 0, 0, "waiting", "继续吗？", "", 7),
            )
        coordination.ensure(self.store)
        with self.store.tx() as db:
            db.execute(
                """INSERT INTO coord_stages(stage_id,run,task,session_id,session,stage,
                   evidence_version,status,question,evidence_json,version,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("stg-1", "run-w", "A", sid, 1, "review", "ev1", "pending",
                 "请复核", json.dumps({"goal": "g", "summary": "s"}), 1, 1, 1),
            )
        self.store.ledger.record_error(sid, stage="gateway", code="blocked_sensitive",
                                       message="blocked by safety gate", action="review")
        self.store.ledger.record_error(sid, stage="validation", code="E1",
                                       message="plain failure", action="fix")
        self.store.ledger.record_judgment("judge-t06-2", session_id=sid,
                                          result="thinking", passed=None)

        out = dashboard.todos(self.root, self.conf)
        cats = {item["key"]: item for item in out["categories"]}
        self.assertEqual(out["counts"]["main_review"], 1)
        self.assertEqual(out["counts"]["human_decision"], 1)
        self.assertEqual(out["counts"]["pending_judgment"], 1)
        self.assertEqual(out["counts"]["safety_blocked"], 1)
        self.assertEqual(out["counts"]["open_errors"], 1)
        self.assertEqual(out["counts"]["suspected_misjudgment"], 0)

        self.assertEqual(cats["main_review"]["items"][0]["stage_id"], "stg-1")
        self.assertIn("goal", cats["main_review"]["items"][0]["evidence_preview"])
        self.assertEqual(cats["human_decision"]["items"][0]["run"], "run-w")
        self.assertNotIn("name", cats["main_review"]["items"][0])
        self.assertEqual(len(cats["safety_blocked"]["items"]), 1)
        self.assertEqual(len(cats["open_errors"]["items"]), 1)
        self.assertEqual(cats["open_errors"]["items"][0]["code"], "E1")

    # ---- real human answers: version matched and single-use --------------

    def test_answer_human_requires_current_version_and_only_once(self):
        with self.store.tx() as db:
            db.execute(
                """INSERT INTO jobs(run,name,spec,state,session,calls,tokens,tools,humans,
                   reason,question,answer,version) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("run-h", "A", "{}", "waiting", 1, 0, 0, 0, 0, "waiting", "确认继续？", "", 4),
            )
        result = dashboard.answer_human(self.root, "run-h", "A", 4, " 继续 ")
        self.assertEqual(result["schema"], "relay-human-answer-v1")
        self.assertTrue(result["ok"])
        job = self.store.get(("run-h", "A"))
        self.assertEqual(job["state"], "running")
        self.assertEqual(job["humans"], 1)
        self.assertEqual(job["answer"], " 继续 ")
        # Replaying the same answer is rejected (settled by the store version).
        with self.assertRaises(ValueError) as caught:
            dashboard.answer_human(self.root, "run-h", "A", 4, "再来一次")
        self.assertIn("已回复", str(caught.exception))
        with self.assertRaises(ValueError):
            dashboard.answer_human(self.root, "run-h", "A", 3, "旧版本")
        with self.assertRaises(ValueError):
            dashboard.answer_human(self.root, "run-h", "A", 4, "   ")

    # ---- quota statement: manual statistics only, never a permission -----

    def test_statement_import_reconciles_without_granting(self):
        payload = {
            "observed_at": "2026-12-26T12:00:00+08:00",
            "amounts": {"gross_micros": 1000, "held_micros": 100,
                        "official_remaining_micros": 900},
            "counts": {"judged": 4, "passed": 3, "qualified": 3},
        }
        out = dashboard.save_statement(self.root, self.conf, payload)
        self.assertTrue(out["ok"])
        self.assertEqual(out["imported"]["limit_change"], 0)
        self.assertFalse(out["imported"]["grants_authorization"])
        self.assertTrue(out["page"]["statement"]["present"])
        self.assertEqual(out["page"]["account"]["gross_micros"], 1000)
        self.assertIsNotNone(out["page"]["reconciliation"])
        self.assertTrue(out["page"]["reconciliation"]["statistics_only"])
        self.assertFalse(out["page"]["reconciliation"]["grants_authorization"])
        file_path = self.conf / "quota-statement.json"
        self.assertTrue(file_path.is_file())
        self.assertEqual(file_path.stat().st_mode & 0o777, 0o600)

        with self.assertRaises(ValueError):
            dashboard.save_statement(self.root, self.conf, {"observed_at": "not-a-date"})
        with self.assertRaises(ValueError):
            dashboard.save_statement(self.root, self.conf, {"api_key": "nope"})

        cleared = dashboard.save_statement(self.root, self.conf, None)
        self.assertTrue(cleared["cleared"])
        self.assertFalse(cleared["page"]["statement"]["present"])

    # ---- route consents: authenticated admin approve/revoke + vision -----

    def _repo_cfg(self):
        repo = Path(self._tmp.name) / "project"
        (repo / ".git").mkdir(parents=True)
        (repo / "a.py").write_text("a", encoding="utf-8")
        (repo / "b.py").write_text("b", encoding="utf-8")
        cfg = tomllib.loads(Path("deploy/relay.toml").read_text(encoding="utf-8"))
        cfg.update(enabled=True, public_repositories=[str(repo)])
        args = {
            "repo": str(repo), "public": True, "paths": ["a.py", "b.py"],
            "tasks": [task()], "plan_id": "PLAN-T06", "plan_version": "v1",
            "source": "plan", "source_id": "src-t06",
        }
        return cfg, args

    def test_consents_approve_revoke_and_vision_confirmation(self):
        cfg, args = self._repo_cfg()
        summary = route.prepare(self.store, args, cfg, lambda _text: None, seed)
        consent_id = summary["consent_id"]
        listed = dashboard.consents(self.root)
        self.assertEqual(listed["pending"], 1)
        item = listed["items"][0]
        self.assertEqual(item["consent_id"], consent_id)
        self.assertTrue({"repo", "paths", "tasks", "destination", "material"} <= set(item))
        self.assertFalse(item["vision_confirmation_required"])

        approved = dashboard.approve_consent(self.root, consent_id)
        self.assertTrue(approved["ok"])
        self.assertEqual(approved["consent"]["status"], "approved")
        revoked = dashboard.revoke_consent(self.root, consent_id)
        self.assertEqual(revoked["consent"]["status"], "revoked")
        with self.assertRaises(ValueError) as caught:
            dashboard.approve_consent(self.root, consent_id)
        self.assertIn("已撤销", str(caught.exception))

        with patch.object(route, "_vision_binding",
                          return_value={"version": "v1", "destination": {"profile": "main"}}):
            vision = route.prepare(self.store, dict(args, vision=True), cfg,
                                   lambda _text: None, seed)
        vlisted = dashboard.consents(self.root)
        vitems = {row["consent_id"]: row for row in vlisted["items"]}
        self.assertTrue(vitems[vision["consent_id"]]["vision_confirmation_required"])
        self.assertEqual(vitems[vision["consent_id"]]["confirmation_labels"],
                         ["图片外发", "文字转交"])
        with self.assertRaises(ValueError) as caught:
            dashboard.approve_consent(self.root, vision["consent_id"], confirm_vision=False)
        self.assertIn("图片外发", str(caught.exception))
        confirmed = dashboard.approve_consent(self.root, vision["consent_id"], confirm_vision=True)
        self.assertTrue(confirmed["confirmed_vision"])

    # ---- export and the authenticated web dispatch -----------------------

    def test_export_is_redacted_and_scoped(self):
        sid = self.claim("run-x", "A")
        req = self.store.ledger.begin_request(sid)
        self.store.ledger.finish_request(
            req, terminal="complete",
            usage={"input_tokens": 10, "total_tokens": 12, "verified": True},
        )
        self.store.ledger.record_error(sid, req, stage="validation", code="E2",
                                       message="plain", action="fix")
        out = dashboard.export_view(self.root)
        self.assertTrue(out["redacted"])
        self.assertEqual(out["counts"]["sessions"], 1)
        self.assertEqual(out["counts"]["requests"], 1)
        text = json.dumps(out, ensure_ascii=False)
        self.assertNotIn("api_key", text.lower())
        self.assertNotIn("authorization", text.lower())
        scoped = dashboard.export_view(self.root, session_id=sid)
        self.assertEqual(scoped["scope"], {"session_id": sid})
        self.assertEqual(scoped["counts"]["sessions"], 1)
        self.assertEqual(dashboard.export_view(self.root, session_id="ses-missing")["ok"], False)
        with self.assertRaises(ValueError):
            dashboard.export_view(self.root, day="not-a-day")

    def test_web_operation_dispatch_and_assets(self):
        with patch.object(web, "ROOT", self.root), patch.object(web, "CONF", self.conf):
            page = web.operation({"op": "dash_sessions", "q": "", "page": "1",
                                  "size": "20", "day": None})
            self.assertEqual(page["schema"], "relay-sessions-page-v1")
            self.assertEqual(page["total"], 0)
            saved = web.operation({"op": "dash_policy_save",
                                   "values": {"review_timeout": 30}})
            self.assertEqual(saved["values"]["review_timeout"], 30)
            policy = web.operation({"op": "dash_policy_read"})
            self.assertEqual(policy["values"]["review_timeout"], 30)

        self.assertIn("/dashboard.js", web.ASSETS)
        self.assertIn("/dashboard.css", web.ASSETS)
        html = Path("web/index.html").read_text(encoding="utf-8")
        for page_id in ("dash", "quota", "analytics", "todos", "policy"):
            self.assertIn('id="%s"' % page_id, html)
            self.assertIn('href="#%s"' % page_id, html)
        for old_id in ("home", "runs", "config", "vision", "updates"):
            self.assertIn('id="%s"' % old_id, html)
        # The five new page ids must not collide with existing document ids.
        for page_id in ("dash", "quota", "analytics", "todos", "policy"):
            self.assertEqual(html.count('id="%s"' % page_id), 1)


    def test_authenticated_dashboard_http(self):
        import http.client
        import threading
        from http.server import HTTPServer
        from relay import webstate

        server = HTTPServer(("127.0.0.1", 0), web.Console)
        server.host = "127.0.0.1:" + str(server.server_port)
        server.auth = web.Auth(b"local fixture")
        thread = threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)

        def call(path, data=None, cookie=""):
            client = http.client.HTTPConnection(server.host, timeout=3)
            headers = {"X-Relay-UI": "1", "Content-Type": "application/json",
                       "Origin": "https://" + server.host, "Cookie": cookie}
            client.request("GET" if data is None else "POST", path,
                           None if data is None else json.dumps(data), headers)
            response = client.getresponse()
            body = response.read()
            client.close()
            return response.status, response.headers, body

        status, headers, _ = call("/api/login", {"password": "local fixture"})
        self.assertEqual(status, 200)
        cookie = headers["Set-Cookie"].split(";")[0]
        (self.conf / "relay.toml").write_bytes(Path("deploy/relay.toml").read_bytes())
        with patch.object(web, "ROOT", self.root), patch.object(web, "CONF", self.conf), \
                patch.object(webstate, "_service_state", return_value="active"), \
                patch.object(web, "request_broker", side_effect=web.operation):
            status, _, body = call("/api/dashboard/sessions?q=&page=1&size=20", cookie=cookie)
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)["schema"], "relay-sessions-page-v1")
            status, _, body = call("/api/dashboard/policy", cookie=cookie)
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)["schema"], "relay-policy-v1")
            status, _, body = call("/api/dashboard/overview", cookie=cookie)
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)["schema"], "relay-dashboard-overview-v1")
            # Unauthenticated dashboard API access is refused.
            self.assertEqual(call("/api/dashboard/sessions?q=")[0], 401)


if __name__ == "__main__":
    unittest.main()
