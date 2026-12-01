import json
from pathlib import Path
from photoflow.audit import AuditLog

def test_audit_log_selected_action(tmp_path: Path):
    log_file = tmp_path / "audit.jsonl"
    audit = AuditLog(log_file, full_inventory=False)
    
    audit.emit(
        event="asset.action",
        fields={
            "account": "scott", 
            "asset_id": "asset-1", 
            "filename": "IMG_1234.HEIC", 
            "action": "downloaded", 
            "dest_path": "C:\\PhotoFlow\\staging\\scott\\IMG_1234.HEIC",
            "size": 1024,
            "created_date": "2025-04-12T18:30:22Z"
        }
    )
    audit.close()
    
    with open(log_file, "r") as f:
        records = [json.loads(line) for line in f]
        
    assert len(records) == 1
    assert records[0]["event"] == "asset.action"
    assert records[0]["account"] == "scott"
    assert records[0]["asset_id"] == "asset-1"
    assert records[0]["filename"] == "IMG_1234.HEIC"
    assert records[0]["action"] == "downloaded"
    assert records[0]["dest_path"] == "C:\\PhotoFlow\\staging\\scott\\IMG_1234.HEIC"

def test_audit_log_seen_full_inventory(tmp_path: Path):
    log_file = tmp_path / "audit.jsonl"
    audit = AuditLog(log_file, full_inventory=True)
    
    audit.emit(
        event="asset.seen",
        fields={
            "account": "scott",
            "asset_id": "asset-2",
            "filename": "IMG_1235.HEIC",
            "size": 2048,
            "created_date": "2025-04-12T18:30:23Z"
        }
    )
    audit.close()
    
    with open(log_file, "r") as f:
        records = [json.loads(line) for line in f]
        
    assert len(records) == 1
    assert records[0]["event"] == "asset.seen"

def test_audit_log_seen_no_full_inventory(tmp_path: Path):
    log_file = tmp_path / "audit.jsonl"
    audit = AuditLog(log_file, full_inventory=False)
    
    audit.emit(
        event="asset.seen",
        fields={
            "account": "scott",
            "asset_id": "asset-3",
            "filename": "IMG_1236.HEIC",
            "size": 4096,
            "created_date": "2025-04-12T18:30:24Z"
        }
    )
    audit.close()
    
    with open(log_file, "r") as f:
        records = [json.loads(line) for line in f]
        
    assert len(records) == 0
