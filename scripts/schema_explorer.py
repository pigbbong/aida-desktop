"""SQL planner가 테이블을 고르는 지도와, 고른 테이블의 저장된 항목을 돌려주는 조회 하나.

모든 테이블의 전체 카탈로그 대신 모델은 먼저 지도를 받는다: 각 테이블의 질의 이름, 표시 이름,
개요(사용자 메모, 또는 데이터를 연결할 때 만든 AI 초안), 정의, 모든 컬럼 이름, 키, 컬럼별 join
("raceId -> races.raceId"), 키에서 읽은 각 테이블의 grain(한 행이 무엇인지, 어떤 선언된 join이
그것을 반복시킬 수 있는지), 그리고 연결·새로고침 때 관찰한 시간 필드의 데이터 범위(``timeRanges``). 그래서 join 위의
합계가 복사본마다 세어지지 않고, 같은 것을 담은 표 중 요청 기간을 덮는 표를 고를 수 있다. 모델은 질문에 필요한
테이블을 ``describe_tables`` 조회 한 번으로 한 번에 고르고, AIDA는 저장된 카탈로그 항목(타입, 설명,
규칙, 값 의미, 키)을 돌려준다. 질문 시점에 데이터에서 계산하는 것은 없으며, AIDA는 관계를
추론하지 않는다: join은 데이터베이스가 선언했거나 사용자가 확인한 것이다. 조회는 provenance를 위해
(결과 없이) 기록한다.
"""

from __future__ import annotations

from typing import Any, Callable, Mapping, Sequence

from llm_planning import _source_document

# 지도가 나열하는 테이블 수. 더 큰 프로젝트는 여기서 자른다(지도가 몇 개를 뺐는지 말한다).
MAX_MAP_TABLES = 500
MAX_MAP_OVERVIEW_CHARACTERS = 300
MAX_DESCRIBED_TABLES = 8


class SchemaExplorer:
    """질의 이름(``sqlTable``)으로 본 프로젝트의 테이블. 저장된 메타데이터로만 답한다.

    ``describe``는 카탈로그 문서를 planner의 전체 항목으로 바꾼다(질의 이름을 더한다).
    """

    def __init__(self, sources: Sequence[Any], tables: Mapping[str, str], describe: Callable[[Mapping[str, Any]], Mapping[str, Any]]) -> None:
        known = [source for source in sources if source.source_id in tables]
        listed = known[:MAX_MAP_TABLES]
        self.omitted = len(known) - len(listed)
        self._names = {source.source_id: tables[source.source_id] for source in listed}
        self._documents = {self._names[source.source_id]: _source_document(source, others=listed) for source in listed}
        self._describe = describe
        # 모델이 한 각 조회(도구와 인자, 결과 없음): planning.sqlChecks.exploration.
        self.calls: list[Mapping[str, Any]] = []
        self.described: dict[str, Mapping[str, Any]] = {}

    def map(self) -> Mapping[str, Any]:
        """모든 테이블을 한 줄씩, 항상 같은 순서로(한 프로젝트의 요청들이 캐시된 앞부분을 공유한다)."""
        tables = []
        for name, document in self._documents.items():
            fields = [field["name"] for field in document.get("fields", ())]
            entry: dict[str, Any] = {"sqlTable": name}
            for key in ("name", "system"):
                if document.get(key):
                    entry[key] = document[key]
            if document.get("note"):
                entry["overview"], entry["overviewBy"] = document["note"][:MAX_MAP_OVERVIEW_CHARACTERS], "USER"
            elif document.get("overview"):
                entry["overview"], entry["overviewBy"] = document["overview"][:MAX_MAP_OVERVIEW_CHARACTERS], "AI_DRAFT"
            if document.get("definitions"):
                entry["definitions"] = document["definitions"]
            # 모든 컬럼 이름: 이름은 싸고, 지도에서 빠진 컬럼은 고를 수 없다.
            entry["columns"] = fields
            if document.get("primaryKey"):
                entry["primaryKey"] = document["primaryKey"]
            grain = self._grain(name)
            if grain:
                entry["grain"] = grain
            joins = sorted({_join_text(item) for item in self._relations(name)})
            if joins:
                entry["joins"] = joins
            # 시간 필드의 데이터 범위(새로고침 시점의 가장 이른 값과 늦은 값). 이 표가 어느 기간을 담는지 고를 때 본다.
            ranges = {field["name"]: [field["timeRange"]["min"], field["timeRange"]["max"]]
                      for field in document.get("fields", ()) if isinstance(field.get("timeRange"), Mapping)}
            if ranges:
                entry["timeRanges"] = ranges
            tables.append(entry)
        result: dict[str, Any] = {"tables": tables}
        if self.omitted:
            result["omittedTables"] = self.omitted
        return result

    def run(self, action: str, arguments: Mapping[str, Any]) -> Mapping[str, Any]:
        """조회에 답한다. 알 수 없는 테이블은 알리고 추측하지 않는다."""
        if action != "describe_tables":
            return {"error": f"Unknown tool '{action}'; use describe_tables or answer."}
        names = _strings(arguments.get("tables"))
        self.calls.append({"tool": action, "tables": names[:MAX_DESCRIBED_TABLES]})
        found, unknown = [], []
        for name in names[:MAX_DESCRIBED_TABLES]:
            table = self._table(name)
            if table is None:
                unknown.append(name)
                continue
            if table not in self.described:
                self.described[table] = self._entry(table)
            found.append(self.described[table])
        result: dict[str, Any] = {"tables": found}
        if unknown:
            result["unknownTables"] = unknown
        if len(names) > MAX_DESCRIBED_TABLES:
            result["notDescribed"] = names[MAX_DESCRIBED_TABLES:]
        return result

    def describe_all(self) -> list[Mapping[str, Any]]:
        """나열된 모든 테이블의 전체 항목, 지도 순서대로(작은 프로젝트의 단일 호출이 모두 읽는다)."""
        for table in self._documents:
            if table not in self.described:
                self.described[table] = self._entry(table)
        return [self.described[table] for table in self._documents]

    def _entry(self, table: str) -> Mapping[str, Any]:
        """planner의 전체 카탈로그 항목. 확인된 관계는 source id 대신 테이블 이름으로 부른다."""
        document = dict(self._describe(self._documents[table]))
        if "confirmedRelationships" in document:
            document["confirmedRelationships"] = [
                {"leftField": item.get("leftField"), "rightTable": self._names.get(str(item.get("rightSourceId"))), "rightField": item.get("rightField")}
                for item in document["confirmedRelationships"]
            ]
        document.pop("sourceId", None)
        grain = self._grain(table)
        if grain:
            document["grain"] = grain
        return document

    def _grain(self, table: str) -> str:
        """선언된 키로만 정하는 한 행의 의미: "one row per id; many rows per couriers.courier_id".

        이 테이블의 primary key 전체가 아닌 foreign key는 여러 행이 부모 행 하나를 공유할 수 있다는 뜻이다.
        여기서 부모를 join하고 부모의 컬럼을 합하면 자식 행마다 한 번씩 세어진다."""
        document = self._documents[table]
        key = list(document.get("primaryKey") or [])
        parts = [f"one row per {', '.join(key)}"] if key else []
        for item in document.get("foreignKeys", ()):
            columns = list(item.get("columns") or [])
            if columns and columns != key:
                parent = str(item.get("referencedTable") or "")
                referenced = ", ".join(str(column) for column in item.get("referencedColumns") or [])
                parts.append(f"many rows per {parent}.{referenced}")
        return "; ".join(parts)

    def _relations(self, table: str) -> list[Mapping[str, Any]]:
        """``table``에서 나가고 들어오는 선언된 foreign key와 사용자가 확인한 관계."""
        found: dict[tuple[str, str], dict[str, Any]] = {}

        def add(other: str | None, pairs: list[list[str]], origin: str) -> None:
            if other and other != table:
                found.setdefault((other, str(pairs)), {"table": other, "on": pairs, "origin": origin})

        by_table = {_bare(name): name for name in self._documents}
        for name, document in self._documents.items():
            for item in document.get("foreignKeys", ()):
                referenced = by_table.get(_bare(str(item.get("referencedTable") or "")))
                pairs = [list(pair) for pair in zip(item.get("columns", ()), item.get("referencedColumns", ()))]
                if name == table:
                    add(referenced, pairs, "DECLARED")
                elif referenced == table:
                    add(name, [[right, left] for left, right in pairs], "DECLARED")
            for item in document.get("confirmedRelationships", ()):
                other = self._names.get(str(item.get("rightSourceId")))
                if name == table:
                    add(other, [[item.get("leftField"), item.get("rightField")]], "CONFIRMED")
                elif other == table:
                    add(name, [[item.get("rightField"), item.get("leftField")]], "CONFIRMED")
        return list(found.values())

    def _table(self, name: str) -> str | None:
        if name in self._documents:
            return name
        matches = [table for table in self._documents if _bare(table) == _bare(name)]
        return matches[0] if len(matches) == 1 else None


def _join_text(relation: Mapping[str, Any]) -> str:
    """"raceId -> races.raceId"(복합 키: "a,b -> t.x,y")."""
    pairs = relation.get("on") or []
    here = ",".join(str(pair[0]) for pair in pairs)
    there = ",".join(str(pair[1]) for pair in pairs)
    return f"{here} -> {relation.get('table')}.{there}"


def _bare(name: str) -> str:
    return name.replace('"', "").replace("`", "").replace("[", "").replace("]", "").lower()


def _strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    return [str(item) for item in value if isinstance(item, (str, int, float))] if isinstance(value, Sequence) else []
