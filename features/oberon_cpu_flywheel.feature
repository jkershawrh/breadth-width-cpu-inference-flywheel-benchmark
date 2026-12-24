Feature: Oberon CPU flywheel — nested model × workload (CDD/BDD)

  Background:
    Given the flywheel matrix at tools/synthetic/flywheel-matrix.yaml
    And workloads W1-W5 fixtures in tools/synthetic/workloads/*.jsonl
    And Oberon cluster 5.0.0 with vllm-cpu runtime and nfs-storage
    And HF pull is whole-process on Oberon (pvc://, not local)

  @T1_3B
  Scenario: T1 care billing meets SLO on CPU baseline
    When I send W1_care (64 in → 64 out) to T1_3B C1_baseline (1 replica, 16Gi KV)
    Then p95_e2e_ms < 3000
    And TTFT_p95_ms is recorded with environment (openshift_version, praxis digest, concurrency)

  @T2_8B
  Scenario: T2 RAG long prompt benefits from KV cache
    When I send W3_rag (2048 in → 64 out) to T2_8B C1_baseline
    And then to T2_8B C4_kv40 (40Gi KV, 2 replicas)
    Then TTFT improves and kv_hit_rate rises
    And evidence is written to docs/evidence/oberon-*-flywheel.md

  @T4_MoE
  Scenario: T4 MoE Base open-weights routes via llm-d prefix-aware
    When I send W4_multiturn (10-turn, 512 in → 128 out) to T4_MoE C4_kv40
    And then to T4_MoE C5_llmd (4 replicas, llm-d prefix-aware)
    Then kv_hit_rate improves (e.g. 61% → 90% family) and TTFT_p95 improves
    And no client code change — only PRAXIS_MODEL + routing

  @boundary
  Scenario: Boundary is method, not quote, until evidence
    Given no docs/evidence/oberon-*-flywheel.md for a cell
    Then no tok/s or capacity claim is published for that cell (RED)
    And sales brief cites only ratio + live demo
