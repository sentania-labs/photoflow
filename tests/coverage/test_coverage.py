import pytest
from pathlib import Path
from photoflow.coverage import CoverageRecord, CoverageGuardError

def test_coverage_guard_success(tmp_path: Path):
    record_path = tmp_path / "coverage.json"
    coverage = CoverageRecord(record_path)
    
    # First time, should not raise
    coverage.check_guard("scott", "2024-04-01T00:00:00Z", "2025-04-01T00:00:00Z", "v1", 0)
    
    # Mark it complete with 0
    coverage.mark_completed("scott", "2024-04-01T00:00:00Z", "2025-04-01T00:00:00Z", "v1", 0)
    
    # Second time with 0, should not raise because previous was 0
    coverage2 = CoverageRecord(record_path)
    coverage2.check_guard("scott", "2024-04-01T00:00:00Z", "2025-04-01T00:00:00Z", "v1", 0)

def test_coverage_guard_failure(tmp_path: Path):
    record_path = tmp_path / "coverage.json"
    coverage = CoverageRecord(record_path)
    
    # Mark it complete with 10 assets
    coverage.mark_completed("scott", "2024-04-01T00:00:00Z", "2025-04-01T00:00:00Z", "v1", 10)
    
    # Next run finds 0 assets -> should raise
    coverage2 = CoverageRecord(record_path)
    with pytest.raises(CoverageGuardError):
        coverage2.check_guard("scott", "2024-04-01T00:00:00Z", "2025-04-01T00:00:00Z", "v1", 0)

def test_coverage_guard_different_version(tmp_path: Path):
    record_path = tmp_path / "coverage.json"
    coverage = CoverageRecord(record_path)
    
    coverage.mark_completed("scott", "2024-04-01T00:00:00Z", "2025-04-01T00:00:00Z", "v1", 10)
    
    # Next run finds 0 but different version -> should not raise
    coverage2 = CoverageRecord(record_path)
    coverage2.check_guard("scott", "2024-04-01T00:00:00Z", "2025-04-01T00:00:00Z", "v2", 0)
