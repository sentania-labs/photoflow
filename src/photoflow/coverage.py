import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict


class CoverageGuardError(Exception):
    pass


class CoverageRecord:
    def __init__(self, record_path: Path | str):
        self.record_path = Path(record_path)
        self.records: Dict[str, Any] = {}
        self._load()

    def _load(self):
        if self.record_path.exists():
            with open(self.record_path, "r", encoding="utf-8") as f:
                self.records = json.load(f)

    def _save(self):
        import os
        self.record_path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = self.record_path.with_suffix(".tmp")
        with open(temp_path, "w", encoding="utf-8") as f:
            json.dump(self.records, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp_path, self.record_path)

    def _make_key(self, account: str, start_utc: str, end_utc: str, query_version: str) -> str:
        return f"{account}|{start_utc}|{end_utc}|{query_version}"

    def check_guard(self, account: str, start_utc: str, end_utc: str, query_version: str, assets_found: int):
        """
        The narrowed empty period guard: it fires only on identical resolved UTC
        interval, same account, compatible query version. A first empty period is a
        visible but successful result.
        """
        key = self._make_key(account, start_utc, end_utc, query_version)
        
        if key in self.records:
            past_assets = self.records[key].get("assets_found", 0)
            if past_assets > 0 and assets_found == 0:
                raise CoverageGuardError(
                    f"Empty period guard fired: interval [{start_utc}, {end_utc}) for account {account} "
                    f"previously found {past_assets} assets, but now found 0. "
                    f"This usually indicates an iCloud query regression hiding results. "
                    f"If you are certain these assets were permanently deleted, remove {self.record_path} to reset the baseline."
                )

    def mark_completed(self, account: str, start_utc: str, end_utc: str, query_version: str, assets_found: int):
        """
        Record that a complete query was executed.
        The caller must only call mark_completed if the run fully traversed the period
        without early termination errors, so that incomplete runs are not recorded as covered.
        """
        key = self._make_key(account, start_utc, end_utc, query_version)
        self.records[key] = {
            "account": account,
            "start_utc": start_utc,
            "end_utc": end_utc,
            "query_version": query_version,
            "assets_found": assets_found,
            "last_completed": datetime.now(timezone.utc).isoformat()
        }
        self._save()
