"""TDD for synthetic stage: gateway_soak, cache_routing_sim, capacity_model, flywheel-matrix"""
from pathlib import Path
import yaml

ROOT = Path(__file__).resolve().parents[2]

def test_flywheel_matrix_exists_and_has_diagonal():
    p = ROOT / "tools/synthetic/flywheel-matrix.yaml"
    assert p.exists(), "flywheel-matrix.yaml missing"
    data = yaml.safe_load(p.read_text())
    assert "outer" in data and "inner_workloads" in data and "inner_configs" in data
    assert "diagonal" in data and len(data["diagonal"]) >= 4
    for tier in ["T1_3B","T2_8B","T3_14B","T4_MoE"]:
        assert tier in data["outer"]
    for w in ["W1_care","W2_noc","W3_rag","W4_multiturn","W5_extract"]:
        assert w in data["inner_workloads"]
    assert "C1_baseline" in data["inner_configs"]
    assert "C5_llmd" in data["inner_configs"]

def test_workload_fixtures_exist():
    for name in ["care_billing","noc_triage","rag_runbook","multiturn_chat","extract_csv"]:
        p = ROOT / f"tools/synthetic/workloads/{name}.jsonl"
        assert p.exists(), f"{p} missing"

def test_cache_routing_sim_runs():
    import subprocess, json
    r = subprocess.run(["python3","tools/synthetic/cache_routing_sim.py","--runs","10","--json"], capture_output=True, text=True, cwd=ROOT)
    assert r.returncode == 0, r.stderr
    data = json.loads(r.stdout)
    assert "mean_hit_rate_round_robin" in data
    assert "mean_hit_rate_prefix_aware" in data

def test_capacity_model_runs():
    import subprocess, json
    r = subprocess.run(["python3","tools/synthetic/capacity_model.py","--concurrent-sessions","20","--json"], capture_output=True, text=True, cwd=ROOT)
    assert r.returncode == 0, r.stderr
    data = json.loads(r.stdout)
    assert "replicas" in data
    assert "fleet_utilization" in data

def test_sales_brief_does_not_quote_fleet_without_evidence():
    p = ROOT / "docs/sales/enablement-telco-cpu-openshift-ai-DORON.md"
    text = p.read_text()
    # Managed endpoint, not governed as default language
    assert "managed" in text.lower()
    # Must cite method/demo, not bare capacity
    assert "ratio" in text.lower() or "live infra" in text.lower()
