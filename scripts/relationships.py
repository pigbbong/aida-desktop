"""애플리케이션 데이터베이스에서 workspace 범위의 관계 발견과 확인."""

from dataclasses import dataclass, asdict, replace
import hashlib
import json
import sqlite3
from pathlib import Path

from analysis_contracts import analysis_source_metadata_from_payload
from analysis_models import AnalysisError


@dataclass(frozen=True)
class Relationship:
    id: str
    leftSourceId: str
    leftField: str
    rightSourceId: str
    rightField: str
    dataType: str
    origin: str = "INFERRED"
    cardinality: str = "UNKNOWN"
    confidence: float = 0.5


def _connection(payload, *, ensure_table=False):
    path = payload.get("applicationDatabase")
    workspace = payload.get("workspaceId")
    if not isinstance(path, str) or not Path(path).is_file() or not isinstance(workspace, str) or not workspace:
        raise AnalysisError("Relationships require an existing application database and Workspace ID.")
    try:
        connection = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=rw", uri=True)
    except sqlite3.Error as error:
        raise AnalysisError("The application database could not be opened for relationships.") from error
    if ensure_table:
        connection.execute("CREATE TABLE IF NOT EXISTS cross_source_relationships (workspace_id TEXT NOT NULL, id TEXT NOT NULL, document TEXT NOT NULL, PRIMARY KEY(workspace_id,id))")
    return connection


def _valid(relation, metadata):
    left = metadata.get(relation.leftSourceId)
    right = metadata.get(relation.rightSourceId)
    return bool(left and right and relation.leftSourceId != relation.rightSourceId and any(f.name == relation.leftField and f.data_type == relation.dataType for f in left.fields) and any(f.name == relation.rightField and f.data_type == relation.dataType for f in right.fields))


def _decode_relationship(document):
    """저장된 JSON을 typed 관계나 안전한 사용자 오류로 바꾼다."""
    try:
        value = json.loads(document)
        if not isinstance(value, dict):
            raise ValueError("relationship document is not an object")
        return Relationship(**value)
    except (TypeError, ValueError, json.JSONDecodeError) as error:
        raise AnalysisError("Persisted relationship metadata is invalid; inspect relationships again.") from error


def load_relationships(payload, metadata):
    if "applicationDatabase" not in payload:
        return ()
    connection = _connection(payload)
    try:
        try:
            rows = connection.execute("SELECT document FROM cross_source_relationships WHERE workspace_id = ? ORDER BY id", (payload["workspaceId"],)).fetchall()
        except sqlite3.OperationalError as error:
            if "no such table" not in str(error).lower():
                raise AnalysisError("Persisted relationship metadata could not be read.") from error
            return ()
        return tuple(relation for (document,) in rows if _valid(relation := _decode_relationship(document), metadata))
    finally:
        connection.close()


def enrich_sources(payload, sources):
    relations = load_relationships(payload, {key: source.metadata for key, source in sources.items()})
    return {key: replace(source, metadata=replace(source.metadata, relationships=tuple(asdict(r) for r in relations if r.leftSourceId == key and r.origin == "USER_CONFIRMED"))) for key, source in sources.items()}


def run_relationships_payload(payload):
    """메타데이터 전용 후보를 살펴본다. 명시적으로 확인해야 planner가 쓸 수 있다."""
    items = payload.get("sources", [])
    from analysis_limits import MAX_REQUEST_SOURCES

    if not isinstance(items, list) or len(items) > MAX_REQUEST_SOURCES:
        raise AnalysisError(f"Relationships accept at most {MAX_REQUEST_SOURCES} source metadata records.")
    metadata = {}
    for item in items:
        source = analysis_source_metadata_from_payload(item["metadata"])
        if source.source_id in metadata:
            raise AnalysisError("Duplicate relationship source IDs.")
        metadata[source.source_id] = source
    existing = {r.id: r for r in load_relationships(payload, metadata)}
    action = payload.get("action")
    if action == "inspect":
        ordered = sorted(metadata.values(), key=lambda source: source.source_id)
        for index, left in enumerate(ordered):
            for right in ordered[index + 1:]:
                right_fields = {(f.name, f.data_type) for f in right.fields}
                for field in left.fields:
                    if (field.name, field.data_type) in right_fields:
                        key = hashlib.sha256(json.dumps([left.source_id, field.name, right.source_id, field.name, field.data_type]).encode()).hexdigest()
                        existing.setdefault(key, Relationship(key, left.source_id, field.name, right.source_id, field.name, field.data_type))
        if len(existing) > 1024:
            raise AnalysisError("Too many relationship candidates; narrow the source scope.")
    elif action == "confirm":
        key = payload.get("relationshipId")
        if key not in existing:
            raise AnalysisError("Relationship is missing or its schema has changed; inspect again.")
        existing[key] = replace(existing[key], origin="USER_CONFIRMED", confidence=1.0)
    else:
        raise AnalysisError("Relationship action must be inspect or confirm.")
    connection = _connection(payload, ensure_table=True)
    try:
        with connection:
            connection.executemany("INSERT OR REPLACE INTO cross_source_relationships VALUES (?, ?, ?)", [(payload["workspaceId"], r.id, json.dumps(asdict(r))) for r in existing.values()])
    finally:
        connection.close()
    return {"relationships": [asdict(r) for r in sorted(existing.values(), key=lambda r: r.id)]}
