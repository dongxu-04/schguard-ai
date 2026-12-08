"""Unit tests for multi-vendor LLM adapters, JSON recovery, bounded Agent loop, and Bench runner."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from schguard.agent import (
    AgentIntent,
    LlmClient,
    ProviderConfig,
    build_provider_config,
    extract_json_object,
    run_agent,
)
from schguard.bench import (
    BenchMatrixReport,
    CaseEvalOutcome,
    VendorEvalSummary,
    evaluate_case_assertions,
    load_providers_from_yaml,
    render_compatibility_markdown,
)
from schguard.core import build_ir_from_netlist
from schguard.core.rules import run_audit
from schguard.eco import EcoExecutionReport, EcoOperationResult, GateCheckResult


def test_extract_json_object_handles_think_tags_fences_and_prose() -> None:
    raw = (
        "<think>让我分析一下这个原理图锁定约束... R10 不能动。</think>\n"
        "下面是解析后的结果：\n"
        "```json\n"
        '{"objective": "修复电源", "locked_components": ["R10"], "locked_nets": ["LED_NET"]}\n'
        "```\n希望能帮到你！"
    )
    obj = extract_json_object(raw)
    assert obj["objective"] == "修复电源"
    assert obj["locked_components"] == ["R10"]
    assert obj["locked_nets"] == ["LED_NET"]


def test_openai_compat_adapter_and_400_response_format_fallback() -> None:
    calls = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        calls.append(body)
        if "response_format" in body:
            return httpx.Response(400, text="response_format unsupported")
        return httpx.Response(
            200,
            json={
                "model": "deepseek-chat-v3",
                "choices": [{"message": {"content": '{"objective":"ok","locked_components":[],"locked_nets":[]}'}}],
                "usage": {"prompt_tokens": 50, "completion_tokens": 20},
            },
        )

    cfg = build_provider_config("deepseek", api_key="sk-test")
    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        client = LlmClient(cfg, http_client=http)
        parsed, resp = client.complete_structured([{"role": "user", "content": "hi"}], AgentIntent)
        assert parsed.objective == "ok"
        assert resp.model_reported == "deepseek-chat-v3"
        assert len(calls) == 2
        assert "response_format" in calls[0]
        assert "response_format" not in calls[1]


def test_gemini_native_and_anthropic_native_protocols() -> None:
    # 1. Gemini native
    def gemini_handler(req: httpx.Request) -> httpx.Response:
        assert ":generateContent" in str(req.url)
        body = json.loads(req.content.decode("utf-8"))
        assert body["generationConfig"]["responseMimeType"] == "application/json"
        return httpx.Response(
            200,
            json={
                "modelVersion": "gemini-2.5-flash-001",
                "candidates": [{"content": {"parts": [{"text": '{"objective":"gemini ok"}'}]}}],
                "usageMetadata": {"promptTokenCount": 40, "candidatesTokenCount": 15},
            },
        )

    cfg_g = build_provider_config("gemini", api_key="AIza-test")
    with httpx.Client(transport=httpx.MockTransport(gemini_handler)) as http:
        parsed_g, resp_g = LlmClient(cfg_g, http_client=http).complete_structured(
            [{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}],
            AgentIntent,
        )
        assert parsed_g.objective == "gemini ok"
        assert resp_g.model_reported == "gemini-2.5-flash-001"

    # 2. Anthropic native
    def claude_handler(req: httpx.Request) -> httpx.Response:
        assert req.headers["x-api-key"] == "sk-ant-test"
        return httpx.Response(
            200,
            json={
                "model": "claude-sonnet-4-20250514",
                "content": [{"type": "text", "text": '{"objective":"claude ok"}'}],
                "usage": {"input_tokens": 30, "output_tokens": 12},
            },
        )

    cfg_c = build_provider_config("anthropic", api_key="sk-ant-test")
    with httpx.Client(transport=httpx.MockTransport(claude_handler)) as http:
        parsed_c, resp_c = LlmClient(cfg_c, http_client=http).complete_structured(
            [{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}],
            AgentIntent,
        )
        assert parsed_c.objective == "claude ok"
        assert resp_c.model_reported == "claude-sonnet-4-20250514"


def test_complete_structured_auto_repairs_malformed_first_output() -> None:
    attempt = {"n": 0}

    def handler(_req: httpx.Request) -> httpx.Response:
        attempt["n"] += 1
        if attempt["n"] == 1:
            txt = "抱歉我没按 JSON 输出"
        else:
            txt = '{"objective": "repaired", "locked_components": ["R10"], "locked_nets": []}'
        return httpx.Response(
            200,
            json={"model": "glm-4-plus", "choices": [{"message": {"content": txt}}], "usage": {}},
        )

    cfg = build_provider_config("zhipu", api_key="zhipu-test")
    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        parsed, _ = LlmClient(cfg, http_client=http).complete_structured(
            [{"role": "user", "content": "test"}],
            AgentIntent,
            max_retries=2,
        )
        assert attempt["n"] == 2
        assert parsed.objective == "repaired"
        assert parsed.locked_components == ["R10"]


def test_run_agent_enforces_whitelist_against_hallucinated_llm_approvals(tmp_path: Path) -> None:
    """Even if an LLM hallucinates unauthorized ECO IDs, the Agent loop must strictly filter by whitelist."""
    nl = {
        "projectId": "p_test",
        "components": {
            "r1": {
                "props": {
                    "Unique ID": "r1",
                    "Designator": "R1",
                    "Value": "10kΩ",
                    "Supplier Part": "C5123581",
                    "JLCPCB Part Class": "Extended Part",
                    "Supplier Footprint": "0603",
                    "Tolerance": "±0.1%",
                    "Temperature Coefficient": "±25ppm/℃",
                },
                "pinInfoMap": {},
            },
            "r2": {
                "props": {
                    "Unique ID": "r2",
                    "Designator": "R2",
                    "Value": "1kΩ",
                    "Supplier Part": "C22548",
                    "JLCPCB Part Class": "Extended Part",
                    "Supplier Footprint": "0603",
                    "Tolerance": "±1%",
                },
                "pinInfoMap": {},
            },
        },
    }
    audit = run_audit(build_ir_from_netlist(nl, project_name="guard_demo"))

    # Simulate an adversarial LLM that tries to approve a non-existent ECO-99 alongside valid ECO-01
    step = {"i": 0}

    def handler(_req: httpx.Request) -> httpx.Response:
        step["i"] += 1
        if step["i"] == 1:
            txt = json.dumps({"objective": "优化BOM", "locked_components": [], "locked_nets": [], "dry_run": True})
        elif step["i"] == 2:
            txt = json.dumps(
                {
                    "approved_op_ids": ["ECO-01", "ECO-99-HALLUCINATED"],
                    "rejected_ops": [],
                    "engineering_diagnosis": "R1 为精密电阻受保护，仅可替换 R2。",
                    "manual_tradeoff_advice": ["保留 R1 原规格"],
                }
            )
        else:
            txt = "已完成审查。"
        return httpx.Response(200, json={"model": "qwen-plus", "choices": [{"message": {"content": txt}}]})

    cfg = build_provider_config("qwen", api_key="qwen-test")
    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        res = run_agent(
            tmp_path,
            "请审查并优化BOM",
            cfg,
            locked_components=["R10"],
            report_dir=tmp_path / "trace_out",
            llm_client=LlmClient(cfg, http_client=http),
            precomputed_audit=audit,
        )
        assert res.decision.approved_op_ids == ["ECO-01"]
        assert "R10" in res.intent.locked_components
        assert Path(res.trace_file).is_file()


def test_load_example_providers_yaml_and_render_compatibility_report() -> None:
    example_yaml = Path(__file__).resolve().parent.parent.parent / "bench" / "providers.example.yaml"
    providers = load_providers_from_yaml(example_yaml)
    vendor_ids = [p.vendor for p in providers]
    # All 6 primary vendors must be enabled in the example template
    assert set(vendor_ids) == {"gemini", "openai", "deepseek", "zhipu", "stepfun", "qwen"}

    matrix = BenchMatrixReport(
        git_commit="abc1234",
        generated_at_utc="2026-12-08 00:00:00 UTC",
        cases_tested=["case01_usbc_i2c_sensor"],
        verified_vendor_count=2,
        vendors=[
            VendorEvalSummary(
                vendor="gemini",
                display_name="Google (Gemini)",
                model_requested="gemini-2.5-flash",
                model_reported="gemini-2.5-flash-001",
                protocol="gemini_native",
                status="PASSED",
                cases_passed=4,
                cases_total=4,
                total_latency_ms=12300,
                total_tokens=2100,
                case_outcomes=[
                    CaseEvalOutcome(
                        case_id="case01_usbc_i2c_sensor",
                        passed=True,
                        status="COMMITTED",
                        detail="err=4->0, ext=3->0",
                        trace_relpath="bench/results/gemini/case01_usbc_i2c_sensor/agent_trace.json",
                        repro_command="schguard agent examples/case01_usbc_i2c_sensor --vendor gemini",
                    )
                ],
            )
        ],
    )
    md = render_compatibility_markdown(matrix)
    assert "实测通过厂商总数**：**2 家**" in md
    assert "gemini-2.5-flash-001" in md
    assert "abc1234" in md
