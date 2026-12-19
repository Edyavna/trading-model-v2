import json

from scripts.sync_registry import sync


def test_leaderboard_updated_from_timestamp_and_prefixed_run(tmp_path):
    folder = tmp_path / "experiments"
    folder.mkdir()
    (tmp_path / "STATE.md").write_text("# State\n", encoding="utf-8")
    evidence = []
    for run_id, expected in [
        ("20261212T063444716528Z", "2026-12-13"),  # catalog date is the floor
        ("20261218T063444716528Z", "2026-12-18"),
        ("h019-20261219-step2b", "2026-12-19"),
    ]:
        evidence.append({"run_id": run_id, "results": {"H-019": {"status": "inconclusive", "evaluated": True}}})
        (folder / "trial-evidence.json").write_text(json.dumps(evidence), encoding="utf-8")
        sync(tmp_path)
        updated = (folder / "LEADERBOARD.md").read_text(encoding="utf-8").splitlines()[3]
        print(run_id, updated)
        assert updated == f"updated: {expected}"
