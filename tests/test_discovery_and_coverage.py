"""P0 tests: Java/Spring Boot & Python business behavior discovery, coverage completeness gate,
scope-shrinking ratchet, and explicit human sign-off (`--allow-exclusions`) for partial coverage.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import yaml

from bpack.contracts import build_discover_prompt, check_contracts
from bpack.coverage import evaluate_coverage
from bpack.discovery import discover_business_surface
from bpack.gate import run_gate
from factory.config import BudgetsConfig, FactoryConfig, PolicyConfig
from factory.drivers.mock import CallbackDriver
from factory.orchestrator import Orchestrator
from tests.helpers import TempWorkspace, git, init_git_repo


SPRING_APP_YML = """\
server:
  servlet:
    context-path: /api
app:
  kafka:
    inbound-topic: orders.inbound
    outbound-topic: orders.settled
"""

SPRING_ORDER_CONTROLLER = """\
package com.example.orders;

import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.web.bind.annotation.*;

@RestController
@RequestMapping("/v1/orders")
@ConditionalOnProperty(prefix = "feature.orders", name = "enabled", havingValue = "true", matchIfMissing = true)
public class OrderController {

    // @DeleteMapping("/commented-out")
    /* @PutMapping("/block-commented") */

    @PostMapping
    public String createOrder() {
        return "created";
    }

    @GetMapping("/{orderId}")
    public String getOrder(@PathVariable String orderId) {
        return orderId;
    }

    @RequestMapping(path = {"/cancel", "/abort"}, method = RequestMethod.POST)
    public String cancelOrder() {
        return "cancelled";
    }

    @ExceptionHandler(IllegalArgumentException.class)
    public String handleBadOrder() {
        return "bad_request";
    }
}
"""

SPRING_ACTUATOR_CONTROLLER = """\
package com.example.orders;
import org.springframework.web.bind.annotation.*;

@RestController
public class HealthController {
    @GetMapping("/actuator/health")
    public String health() { return "UP"; }
}
"""

SPRING_KAFKA_CONSUMER = """\
package com.example.orders;

import org.springframework.kafka.annotation.KafkaListener;
import org.springframework.kafka.core.KafkaTemplate;
import org.springframework.cloud.openfeign.FeignClient;
import java.net.Socket;

@FeignClient(name = "billing-service")
interface BillingClient {}

public class OrderEventConsumer {
    private KafkaTemplate<String, String> kafkaTemplate;

    @KafkaListener(topics = "${app.kafka.inbound-topic}")
    public void onOrder(String payload) throws Exception {
        Socket sock = new Socket("127.0.0.1", 9000);
        kafkaTemplate.send("${app.kafka.outbound-topic}", payload);
    }

    @KafkaListener(topics = {"${app.kafka.retry-topic:orders.retry}", "orders.dlq"})
    public void onRetry(String payload) {}
}
"""

SPRING_INTEGRATION_TEST = """\
package com.example.orders;

import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.kafka.test.context.EmbeddedKafka;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.RestController;

@SpringBootTest
@EmbeddedKafka
public class OrderFlowIT {
    @RestController
    static class TestOnlyController {
        @GetMapping("/test-only-endpoint")
        public String ignoreMe() { return "ignore"; }
    }
}
"""


def _write_spring_monorepo(root: Path) -> Path:
    order_mod = root / "services" / "order-service"
    (order_mod / "src/main/resources").mkdir(parents=True)
    (order_mod / "src/main/java/com/example/orders").mkdir(parents=True)
    (order_mod / "src/test/java/com/example/orders").mkdir(parents=True)
    (order_mod / "pom.xml").write_text("<project/>\n", encoding="utf-8")
    (order_mod / "src/main/resources/application.yml").write_text(SPRING_APP_YML, encoding="utf-8")
    (order_mod / "src/main/java/com/example/orders/OrderController.java").write_text(
        SPRING_ORDER_CONTROLLER, encoding="utf-8"
    )
    (order_mod / "src/main/java/com/example/orders/HealthController.java").write_text(
        SPRING_ACTUATOR_CONTROLLER, encoding="utf-8"
    )
    (order_mod / "src/main/java/com/example/orders/OrderEventConsumer.java").write_text(
        SPRING_KAFKA_CONSUMER, encoding="utf-8"
    )
    (order_mod / "src/test/java/com/example/orders/OrderFlowIT.java").write_text(
        SPRING_INTEGRATION_TEST, encoding="utf-8"
    )

    # Sibling monorepo service (must NOT bleed into order-service discovery!)
    billing_mod = root / "services" / "billing-service"
    (billing_mod / "src/main/java/com/example/billing").mkdir(parents=True)
    (billing_mod / "pom.xml").write_text("<project/>\n", encoding="utf-8")
    (billing_mod / "src/main/java/com/example/billing/BillingController.java").write_text(
        "import org.springframework.web.bind.annotation.*;\n"
        "@RestController public class BillingController {\n"
        "  @PostMapping(\"/billing/charge\") public String charge() { return \"ok\"; }\n"
        "}\n",
        encoding="utf-8",
    )
    return order_mod


class TestSpringBootDiscoveryAndCoverageGate(unittest.TestCase):
    def test_java_spring_boot_monorepo_discovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_spring_monorepo(root)

            # Works both when targeting subproject dir and when targeting gitignored target/*.jar path
            for src_arg in ("services/order-service", "services/order-service/target/order-service.jar"):
                surface = discover_business_surface(root, src_arg)
                self.assertIn("java", surface.languages)
                self.assertEqual(
                    set(surface.operations_by_protocol["http"]),
                    {
                        "POST /api/v1/orders",
                        "GET /api/v1/orders/{orderId}",
                        "POST /api/v1/orders/cancel",
                        "POST /api/v1/orders/abort",
                        "GET /api/actuator/health",
                    },
                )
                self.assertEqual(
                    set(surface.operations_by_protocol["kafka"]),
                    {"orders.inbound", "orders.retry", "orders.dlq"},
                )
                # Sibling service and test-only controller are excluded
                self.assertNotIn("POST /billing/charge", surface.operations_by_protocol["http"])
                self.assertFalse(
                    any("test-only-endpoint" in r for r in surface.operations_by_protocol["http"])
                )
                # Conditional branches, error handlers, downstream hints, and ITs are captured
                self.assertEqual(len(surface.conditional_branches), 1)
                self.assertEqual(surface.conditional_branches[0]["property"], "feature.orders.enabled")
                self.assertTrue(any(e["kind"] == "ExceptionHandler" for e in surface.error_paths))
                down_kinds = {d["kind"] for d in surface.downstream_hints}
                self.assertEqual(down_kinds, {"http", "kafka", "tcp"})
                self.assertEqual(
                    surface.integration_tests,
                    ("services/order-service/src/test/java/com/example/orders/OrderFlowIT.java",),
                )

            prompt = build_discover_prompt("001-orders", "services/order-service", root=root)
            self.assertIn("Discovered Business Surface (Mandatory Coverage Scope)", prompt)
            self.assertIn("`orders.inbound`", prompt)
            self.assertIn("`POST /api/v1/orders/cancel`", prompt)

    def test_coverage_gate_catches_cherry_picked_contract_and_wildcard_exclusion(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_spring_monorepo(root)
            (root / "specs/systems").mkdir(parents=True)
            fdir = root / "specs/001-orders"
            fdir.mkdir(parents=True)

            # AI cherry-picks ONLY `GET /api/v1/orders/{id}` and tries to hide Kafka + other HTTP routes
            boundary = {
                "system": "orders",
                "owner": "tony",
                "version": 1,
                "declared_at": "2026-01-01",
                "faces": {
                    "upstream": [{"protocol": "http", "operations": ["GET /api/v1/orders/{id}"]}],
                    "user": [{"surface": "http", "observables": ["response"]}],
                    "downstream": [],
                },
                "outcomes": {"ok": "200"},
                "exclude": [{"what": "*", "why": "lazy wildcard", "risk_owner": "ai"}],
                "state": {"files": {"mode": "read-only", "paths": "per trace"}},
                "env": {"clock": "fixed"},
                "comparators": [{"path": "response.status", "mode": "exact"}],
                "unknowns": [],
            }
            pack = {
                "pack": "orders/api",
                "version": 1,
                "boundary": "orders@1",
                "owner": "tony",
                "updated_at": "2026-01-01",
                "behaviors": [{
                    "id": "BEH-1", "title": "get order", "requirements": ["FR-001"],
                    "given": "id", "when": "GET", "then": "200",
                    "examples": ["TR-1"], "comparators": ["response.status"], "since": 1,
                }],
            }
            (root / "specs/systems/orders.boundary.yaml").write_text(yaml.safe_dump(boundary), encoding="utf-8")
            (fdir / "behaviors.yaml").write_text(yaml.safe_dump(pack), encoding="utf-8")
            (fdir / "spec.md").write_text(
                "# Orders\n\n- FR-001: get order\n- FR-002: settle order from kafka\n\n## Open questions\n",
                encoding="utf-8",
            )
            (fdir / "corpus.jsonl").write_text(
                json.dumps({
                    "id": "TR-1", "behavior": "BEH-1", "boundary": "orders@1", "outcome": "ok",
                    "inbound": {"method": "GET", "path": "/api/v1/orders/42"},
                    "state": {"paths": []}, "env": {"clock": "fixed"},
                    "outbound": {"response": {"status": 200}}, "source": "hand",
                }) + "\n",
                encoding="utf-8",
            )
            # AI even tries to lie in runner.yaml `routes:`!
            (fdir / "runner.yaml").write_text(
                "root: services/order-service\n"
                "source: target/order-service.jar\n"
                "interpreter: [java, -jar]\n"
                "protocol: http\n"
                "routes: ['GET /api/v1/orders/{id}']\n",
                encoding="utf-8",
            )

            # 1. check_contracts flags uncovered FR-002 immediately
            cc = check_contracts(root, ["001-orders"])
            self.assertGreater(cc["summary"]["errors"], 0)
            self.assertTrue(
                any("FR-002" in i["message"] for i in cc["features"][0]["issues"]),
                cc["features"][0]["issues"],
            )

            # 2. evaluate_coverage rejects wildcard '*', flags missing kafka protocol,
            #    matches `{id}` to `{orderId}`, and flags uncovered FR-002!
            cov = evaluate_coverage(root, feature_id="001-orders")
            self.assertFalse(cov.gate_ok)
            self.assertFalse(cov.coverage_complete)
            self.assertIn("kafka", cov.missing_protocols)
            self.assertIn("POST /api/v1/orders", cov.missing_business_operations["http"])
            self.assertNotIn("GET /api/v1/orders/{orderId}", cov.missing_business_operations["http"])
            self.assertIn("FR-002", cov.uncovered_requirements)
            self.assertTrue(any("blanket wildcard" in e for e in cov.errors))


MULTI_ROUTE_HTTP_APP = """\
import http.server
import json
import os

ROUTES = ["GET /health", "GET /orders", "POST /orders"]


class Handler(http.server.BaseHTTPRequestHandler):
    def _send(self, code, payload):
        body = json.dumps(payload, sort_keys=True).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/health":
            self._send(200, {"status": "UP"})
        elif self.path == "/orders":
            self._send(200, {"orders": ["ord-1"]})
        else:
            self._send(404, {"error": "not_found"})

    def do_POST(self):
        if self.path == "/orders":
            self._send(201, {"created": "ord-2"})
        else:
            self._send(404, {"error": "not_found"})

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8000"))
    http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
"""


class TestAdoptAntiScopeShrinkingAndHumanExclusionSignoff(unittest.TestCase):
    def setUp(self) -> None:
        self.tw = TempWorkspace()
        self.repo = init_git_repo(self.tw.tmp / "orders-repo")
        (self.repo / "src/orders_app.py").write_text(MULTI_ROUTE_HTTP_APP, encoding="utf-8")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-m", "add multi-route orders app")

    def tearDown(self) -> None:
        self.tw.cleanup()

    def _write_orders_contract(
        self,
        wd: Path,
        fid: str,
        *,
        include_post: bool,
        exclude_post: bool = False,
        open_question: str | None = None,
    ) -> None:
        ops = ["GET /orders"] + (["POST /orders"] if include_post else [])
        exclude = [{"what": "GET /health", "why": "liveness probe", "risk_owner": "ops"}]
        if exclude_post:
            exclude.append({"what": "POST /orders", "why": "requires external HSM", "risk_owner": "payments"})

        (wd / "specs/systems").mkdir(parents=True, exist_ok=True)
        (wd / "specs/systems/orders.boundary.yaml").write_text(
            yaml.safe_dump({
                "system": "orders",
                "owner": "tony",
                "version": 1,
                "declared_at": "2026-01-01",
                "faces": {
                    "upstream": [{"protocol": "http", "operations": ops}],
                    "user": [{"surface": "http", "observables": ["response"]}],
                    "downstream": [],
                },
                "outcomes": {"ok": "handled"},
                "exclude": exclude,
                "state": {"files": {"mode": "read-only", "paths": "per trace"}},
                "env": {"clock": "fixed"},
                "comparators": [
                    {"path": "response.status", "mode": "exact"},
                    {"path": "response.body", "mode": "exact"},
                ],
                "unknowns": [],
            }),
            encoding="utf-8",
        )
        behaviors = [{
            "id": "BEH-GET", "title": "list orders", "requirements": ["FR-001"],
            "given": "service up", "when": "GET /orders", "then": "returns orders",
            "examples": ["TR-GET"], "comparators": ["response.status", "response.body"], "since": 1,
        }]
        rows = [{
            "id": "TR-GET", "behavior": "BEH-GET", "boundary": "orders@1", "outcome": "ok",
            "inbound": {"method": "GET", "path": "/orders"},
            "state": {"paths": []}, "env": {"clock": "fixed"},
            "outbound": {"response": {"status": 200, "body": '{"orders": ["ord-1"]}'}},
            "source": "hand",
        }]
        if include_post:
            behaviors.append({
                "id": "BEH-POST", "title": "create order", "requirements": ["FR-002"],
                "given": "service up", "when": "POST /orders", "then": "creates order",
                "examples": ["TR-POST"], "comparators": ["response.status", "response.body"], "since": 1,
            })
            rows.append({
                "id": "TR-POST", "behavior": "BEH-POST", "boundary": "orders@1", "outcome": "ok",
                "inbound": {"method": "POST", "path": "/orders"},
                "state": {"paths": []}, "env": {"clock": "fixed"},
                "outbound": {"response": {"status": 201, "body": '{"created": "ord-2"}'}},
                "source": "hand",
            })

        fdir = wd / "specs" / fid
        (fdir / "behaviors.yaml").write_text(
            yaml.safe_dump({
                "pack": "orders/http", "version": 1, "boundary": "orders@1",
                "owner": "tony", "updated_at": "2026-01-01", "behaviors": behaviors,
            }),
            encoding="utf-8",
        )
        oq_line = f"- [ ] {open_question}\n" if open_question else ""
        (fdir / "spec.md").write_text(f"# Orders\n\n## Open questions\n{oq_line}", encoding="utf-8")
        (fdir / "corpus.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        # Notice: on cherry-picked attempts, AI even tries to lie in runner.yaml `routes: ops`!
        (fdir / "runner.yaml").write_text(
            yaml.safe_dump({"source": "src/orders_app.py", "root": ".", "protocol": "http", "routes": ops}),
            encoding="utf-8",
        )

    def test_adopt_blocks_cherry_picking_and_unilateral_exclusion_until_full_coverage(self) -> None:
        prompts: list[str] = []

        def contract_fn(task):
            prompts.append(task.prompt)
            fid = next(p.name for p in (task.workdir / "specs").iterdir() if p.is_dir() and p.name.startswith("001-"))
            attempt = len(prompts)
            if attempt == 1:
                # Attempt 1: cherry-pick only GET /orders and shrink runner.yaml routes
                self._write_orders_contract(task.workdir, fid, include_post=False, exclude_post=False)
            elif attempt == 2:
                # Attempt 2: try to cheat by unilaterally excluding POST /orders without human sign-off
                self._write_orders_contract(task.workdir, fid, include_post=False, exclude_post=True)
            else:
                # Attempt 3: cover all business behaviors (GET /orders + POST /orders)
                self._write_orders_contract(task.workdir, fid, include_post=True, exclude_post=False)
            return 0, f"attempt {attempt}"

        cfg = FactoryConfig(
            owner="tony",
            bp_home=None,
            deliver="local-commit",
            budgets=BudgetsConfig(contract_attempts=4, coding_attempts=2, stuck_repeat_limit=3),
            policy=PolicyConfig(verify_discriminating=True),
        )
        orch = Orchestrator(self.repo, cfg, contract_driver=CallbackDriver(contract_fn, name="mock-ai"))
        state = orch.run_adopt(source="src/orders_app.py", auto_approve=True)
        self.assertEqual(state.status, "delivered", state.last_error)
        self.assertEqual(len(prompts), 3)
        self.assertIn("Missing Business Paths", prompts[1])
        self.assertIn("POST /orders", prompts[1])
        self.assertIn("Unauthorized Business Path Exclusion Blocked", prompts[2])
        self.assertTrue(state.metadata["coverage_summary"]["coverage_complete"])

    def test_partial_coverage_never_auto_approves_and_requires_allow_exclusions_flag(self) -> None:
        calls = {"n": 0}

        def contract_fn(task):
            calls["n"] += 1
            fid = next(p.name for p in (task.workdir / "specs").iterdir() if p.is_dir() and p.name.startswith("001-"))
            if calls["n"] == 1:
                # Attempt 1 raises an explicit open question asking human permission to exclude POST /orders
                self._write_orders_contract(
                    task.workdir,
                    fid,
                    include_post=False,
                    exclude_post=True,
                    open_question="Exclude POST /orders because external HSM simulator is unavailable?",
                )
            else:
                # Attempt 2 (after human answered) resolves the open question and keeps the exclusion
                self._write_orders_contract(task.workdir, fid, include_post=False, exclude_post=True)
            return 0, "ok"

        cfg = FactoryConfig(
            owner="tony",
            bp_home=None,
            deliver="local-commit",
            budgets=BudgetsConfig(contract_attempts=4, coding_attempts=2, stuck_repeat_limit=3),
            policy=PolicyConfig(verify_discriminating=True),
        )
        orch = Orchestrator(self.repo, cfg, contract_driver=CallbackDriver(contract_fn, name="mock-ai"))

        # Even with auto_approve=True, open question pauses first
        st1 = orch.run_adopt(source="src/orders_app.py", auto_approve=True)
        self.assertEqual(st1.status, "waiting_human")
        self.assertEqual(st1.escalation_reason, "open_questions")

        # Human authorizes exclusion in answer -> resume passes tests, then pauses for partial_coverage_approval!
        orch.approve(st1.run_id, answers={"OQ-001": "Exclude POST /orders for baseline v1"})
        st2 = orch.resume(st1.run_id)
        self.assertEqual(st2.status, "waiting_human")
        self.assertEqual(st2.escalation_reason, "partial_coverage_approval")
        self.assertFalse(st2.metadata["coverage_summary"]["coverage_complete"])

        # Plain --accept-chg WITHOUT --allow-exclusions MUST be rejected!
        with self.assertRaises(ValueError) as ctx:
            orch.approve(st1.run_id, accept_chg=True)
        self.assertIn("--allow-exclusions", str(ctx.exception))

        # Explicit --allow-exclusions signs off and lands; gate report records tests_passed=True, coverage_complete=False!
        orch.approve(st1.run_id, accept_chg=True, allow_exclusions=True)
        final = orch.resume(st1.run_id)
        self.assertEqual(final.status, "delivered", final.last_error)

        git(self.repo, "checkout", "factory/integration")
        gate_rep = run_gate(self.repo, features=(str(final.feature_id),))
        self.assertTrue(gate_rep.ok)
        self.assertTrue(gate_rep.tests_passed)
        self.assertFalse(gate_rep.coverage_complete)


if __name__ == "__main__":
    unittest.main()
