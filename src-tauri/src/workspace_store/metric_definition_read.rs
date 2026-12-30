//! 저장된 카드 편집기 정의 읽기: 지금 모양(`MetricDefinition`)이면 그대로, 2026-12-19 첫 모양(값 하나·`groupBy`·`limit`,
//! 필드는 이름 글자)이면 지금 모양으로 옮겨 읽는다. 저장된 글은 바꾸지 않는다(카드를 고쳐 넣을 때 새 모양으로 저장된다).
//! 옮기는 규칙(tests/fixtures/contracts/metric-definition.json `legacy`): 필드는 카드의 테이블 것, 값은 `measures` 하나,
//! 기준은 `groups` 하나, `limit`은 글자 기준이면 큰 값부터 그 개수(`rank`), 시간 기준이면 없음(첫 모양은 최근 N개 시간을 남겼고,
//! 지금 모양의 개수는 값 순서라 같은 뜻이 아니다. 카드의 저장된 계획과 결과는 그대로라 갱신 값은 바뀌지 않는다).
use crate::{
    MetricChart, MetricDefinition, MetricFieldRef, MetricFilter, MetricFilterOperator, MetricGroup, MetricMeasure, MetricMeasureKind,
    MetricPeriod, MetricRank, MetricRankDirection, MetricTimeGrain,
};
use serde::Deserialize;
use serde_json::Value;

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
struct FirstDefinition {
    source_id: String,
    measure: FirstMeasure,
    group_by: Option<FirstGroup>,
    period: Option<FirstPeriod>,
    #[serde(default)]
    filters: Vec<FirstFilter>,
    limit: u32,
    chart: MetricChart,
}

#[derive(Deserialize)]
struct FirstMeasure {
    kind: MetricMeasureKind,
    field: Option<String>,
}

#[derive(Deserialize)]
struct FirstGroup {
    field: String,
    grain: Option<MetricTimeGrain>,
}

#[derive(Deserialize)]
struct FirstPeriod {
    field: String,
    relative: Option<String>,
    start: Option<String>,
    end: Option<String>,
}

#[derive(Deserialize)]
struct FirstFilter {
    field: String,
    operator: MetricFilterOperator,
    #[serde(default)]
    values: Vec<Value>,
}

/// 저장된 정의 글을 읽는다. 어느 모양으로도 읽지 못하면 None(카드는 보이고 "카드 편집"만 없다).
pub(super) fn stored_metric_definition(json: &str) -> Option<MetricDefinition> {
    let value: Value = serde_json::from_str(json).ok()?;
    if value.get("measures").is_some() {
        return serde_json::from_value(value).ok();
    }
    let first: FirstDefinition = serde_json::from_value(value).ok()?;
    let source = first.source_id.clone();
    let field = |name: String| MetricFieldRef { source_id: source.clone(), field: name };
    let rank = match &first.group_by {
        Some(group) if group.grain.is_none() => {
            Some(MetricRank { direction: MetricRankDirection::Top, by: 0, count: Some(first.limit), percent: None })
        }
        _ => None,
    };
    Some(MetricDefinition {
        source_id: first.source_id.clone(),
        joins: Vec::new(),
        period: first.period.map(|period| MetricPeriod {
            field: field(period.field),
            relative: period.relative,
            start: period.start,
            end: period.end,
        }),
        filters: first
            .filters
            .into_iter()
            .map(|item| MetricFilter { field: field(item.field), operator: item.operator, values: item.values })
            .collect(),
        measures: vec![MetricMeasure::Aggregate { kind: first.measure.kind, field: first.measure.field.map(field) }],
        groups: first.group_by.map(|group| MetricGroup { field: field(group.field), grain: group.grain }).into_iter().collect(),
        rank,
        chart: first.chart,
        arrays: Vec::new(),
    })
}

#[cfg(test)]
mod tests {
    use super::stored_metric_definition;

    #[test]
    fn the_first_shape_is_read_as_the_current_one() {
        let fixture: serde_json::Value =
            serde_json::from_str(include_str!("../../../tests/fixtures/contracts/metric-definition.json")).unwrap();
        let legacy = &fixture["legacy"];
        for (stored, read) in [("stored", "read"), ("storedByMonth", "readByMonth")] {
            let definition = stored_metric_definition(&legacy[stored].to_string()).unwrap();
            assert_eq!(serde_json::to_value(&definition).unwrap(), legacy[read], "{stored}");
        }
        for current in fixture["definitions"].as_array().unwrap() {
            let definition = stored_metric_definition(&current.to_string()).unwrap();
            assert_eq!(&serde_json::to_value(&definition).unwrap(), current);
        }
        assert!(stored_metric_definition("{\"sourceId\": 1}").is_none());
        assert!(stored_metric_definition("not json").is_none());
    }
}
