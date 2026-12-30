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


def test_single_report(tmp_path):
    import pytest

    from scripts.sync_registry import snapshot

    folder = tmp_path / "artifacts" / "runs" / "h027-20261220-dev"
    folder.mkdir(parents=True)
    file = folder / "report.json"
    good = {"run_id": folder.name, "status": "stop"}
    file.write_text(json.dumps(good))
    rows, n, count = snapshot(tmp_path)
    assert (n, count) == (1, 1)
    assert rows == [dict(run_id=folder.name, hypothesis="H-027", status="stop", n_trials=1)]
    for bad in (
        {"run_id": folder.name},
        {**good, "results": {}},
        {**good, "status": ""},
        {**good, "run_id": "h27-test"},
        {**good, "status": None},
        {**good, "evaluated": False},
    ):
        file.write_text(json.dumps(bad))
        with pytest.raises(ValueError):
            snapshot(tmp_path)
    file.write_text(json.dumps(good))
    (tmp_path / "experiments").mkdir()
    evidence = tmp_path / "experiments" / "trial-evidence.json"
    for status in ("stop", "inconclusive"):
        evidence.write_text(
            json.dumps(
                [dict(run_id=folder.name, results={"H-027": dict(status=status, evaluated=True)})]
            )
        )
        if status == "stop":
            assert snapshot(tmp_path) == (rows, n, count)
        else:
            with pytest.raises(ValueError, match="Trial evidence differs"):
                snapshot(tmp_path)


def test_leaderboard_keeps_later_header_date_only(tmp_path):
    folder = tmp_path / "experiments"
    folder.mkdir()
    (tmp_path / "STATE.md").write_text("# State\n", encoding="utf-8")
    page = folder / "LEADERBOARD.md"
    sync(tmp_path)
    expected = page.read_text(encoding="utf-8").replace("updated: 2026-12-13", "updated: 2026-12-22")
    assert "updated: 2026-12-22" in expected
    page.write_text(expected + "updated: 2027-01-01\n", encoding="utf-8")
    sync(tmp_path)
    assert page.read_text(encoding="utf-8") == expected


def test_single_horizon_evidence_and_count(tmp_path):
    from scripts.sync_registry import snapshot

    folder = tmp_path / "artifacts" / "runs" / "example"
    folder.mkdir(parents=True)
    evidence = tmp_path / "experiments" / "trial-evidence.json"
    evidence.parent.mkdir()
    results = {
        "H-048": {"status": "inconclusive", "horizon": 1},
        "H-049": {"status": "inconclusive", "horizon": 10},
        "H-050": {"status": "inconclusive", "horizon": 1, "evaluated": False},
        "H-051": {"status": "inconclusive"},
    }
    report = {"run_id": folder.name, "results": results}
    (folder / "report.json").write_text(json.dumps(report), encoding="utf-8")
    expected = {
        key: {"status": "inconclusive", "evaluated": key in {"H-048", "H-049"}}
        for key in results
    }
    evidence.write_text(json.dumps([{"run_id": folder.name, "results": expected}]), encoding="utf-8")
    rows, runs, trials = snapshot(tmp_path)
    previous = 0
    for row in rows:
        print(results[row["hypothesis"]], "trial delta", row["n_trials"] - previous)
        previous = row["n_trials"]
    assert (runs, trials) == (1, 2)
    assert [row["n_trials"] for row in rows] == [1, 2, 2, 2]
    assert snapshot(tmp_path, local=False) == (rows, runs, trials)
