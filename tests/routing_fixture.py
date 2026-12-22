"""A synthetic two-pass drawing workflow for scheduling and graph tests."""
from game_loop_studio import flows, store

FLOW = """schema_version: 1
id: drawing_test
name: 纸上花园 · 图标
entry: draft_make
capabilities: {produce: 制作, review: 复核, verify: 脚本检查}
stages:
  - id: draft_make
    name: 草图制作
    kind: agent
    required_capabilities: [produce]
    prompt_file: task.md
    locks: [drawing]
    worker_routes: {agy: {}, kimi: {}}
    transitions: {PASS: draft_check}
  - id: draft_check
    name: 草图检查
    kind: script
    required_capabilities: [verify]
    script: check.py
    transitions: {PASS: draft_review, REWORK: draft_make}
  - id: draft_review
    name: 草图复核
    kind: agent
    required_capabilities: [review]
    prompt_file: task.md
    review_order: [codex, agy]
    transitions: {PASS: final_make, REWORK: draft_make}
  - id: final_make
    name: 定稿制作
    kind: agent
    required_capabilities: [produce]
    prompt_file: task.md
    locks: [drawing]
    worker_routes: {agy: {}, kimi: {ruling: 定稿返修}}
    transitions: {PASS: final_check}
  - id: final_check
    name: 定稿检查
    kind: script
    required_capabilities: [verify]
    script: check.py
    transitions: {PASS: final_review, REWORK: final_make}
  - id: final_review
    name: 定稿复核
    kind: agent
    required_capabilities: [review]
    review_order: [codex, agy]
    prompt_file: task.md
    transitions: {PASS: done, REWORK: final_make}
  - {id: done, name: 完成, kind: terminal}
"""


def routing_group(db):
    folder = store.data_dir(db) / "packs" / "drawing_test"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "task.md").write_text("按工单绘制或复核图标。", encoding="utf-8")
    (folder / "check.py").write_text("# Synthetic validator, receipts supplied by tests.", encoding="utf-8")
    path = folder / "workflow.yaml"
    path.write_text(FLOW, encoding="utf-8")
    return flows.activate(db, path), folder
