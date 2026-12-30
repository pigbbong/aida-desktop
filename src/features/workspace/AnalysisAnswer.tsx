import { useLayoutEffect, useRef, useState, type CSSProperties } from "react";
import type { AnalysisAnswerList, AnalysisAnswerTable, AnalysisResultRecord } from "../../types/domain";
import type { Copy } from "./i18n";

/**
 * 분석 답 본문(result-display.md "답", ui-foundation §9.3). 결과에 `answerParts`가 있으면 답 문장 → 항목 목록 → 안내 순서로 나눠 그린다.
 * 목록은 순위 번호·이름·값(오른쪽 정렬, 같은 자리 폭의 숫자)으로 한 줄씩, 나열하지 않은 나머지는 상세 결과표로 안내한다.
 * 값이나 이름이 여럿이라 한 줄로 읽히지 않는 결과는 목록 대신 열 이름이 있는 표다(넓으면 표 안에서 가로로 넘기고 첫 열은 남는다).
 * 안내(참고·확인 필요)는 한 줄씩 보조 글씨로. 조각이 없는 예전 결과는 지금처럼 `answer.text` 한 문단이다.
 * 값 글은 sidecar가 답 문장과 같은 서식으로 채운 것이라 여기서 다시 서식을 입히지 않는다.
 */
export function AnalysisAnswer({ result, text, copy }: { result: AnalysisResultRecord; text: string; copy: Copy }) {
  const parts = result.answerParts;
  if (!parts || (!parts.lead && !parts.list && !parts.table)) return <p className="analysis-answer" aria-label={copy.answer}>{text}</p>;
  return (
    <div className="analysis-answer" aria-label={copy.answer}>
      {parts.lead && <p className="analysis-answer-lead">{parts.lead}</p>}
      {parts.fixed && parts.fixed.length > 0 && (
        <p className="analysis-answer-fixed">{parts.fixed.map((item) => `${item.label}: ${item.value}`).join(" · ")}</p>
      )}
      {parts.list && (parts.list.valueLabels.length > LISTED_VALUES
        ? <AnswerTable table={listAsTable(parts.list)} copy={copy} /> : <AnswerList list={parts.list} copy={copy} />)}
      {parts.table && <AnswerTable table={parts.table} copy={copy} />}
      {(parts.notes ?? []).map((note, index) => <p key={index} className="analysis-answer-note">{note}</p>)}
    </div>
  );
}

/** 목록 한 줄에 읽히는 값의 수(sidecar `answer_text.LISTED_VALUES`와 같다). 예전에 저장한 답의 목록은 이보다 값이 많을 수 있다. */
const LISTED_VALUES = 3;

/** 값이 많은 예전 목록을 표로: 이름 열에는 저장된 이름이 없다. */
function listAsTable(list: AnalysisAnswerList): AnalysisAnswerTable {
  return {
    columns: [{ label: "", value: false }, ...list.valueLabels.map((label) => ({ label, value: true }))],
    ranked: list.ranked, more: list.more, rows: list.items.map((item) => [item.name, ...item.values]),
  };
}

/**
 * 가로로 넘기는 표에서 일부만 보이는 열(고정한 첫 열이나 오른쪽 끝에 걸친 열)의 번호. 앞자리가 가려진 숫자는 다른 값으로 읽히므로
 * 그 열의 글은 비운다. 보이는 폭보다 넓은 열은 어디로 넘겨도 다 보일 수 없어 그대로 둔다.
 */
function usePartlyHiddenColumns(columnCount: number) {
  const scroller = useRef<HTMLDivElement>(null);
  const [hidden, setHidden] = useState<string>("");
  useLayoutEffect(() => {
    const box = scroller.current;
    if (!box) return;
    const measure = () => {
      const heads = [...box.querySelectorAll("thead th")].map((cell) => cell.getBoundingClientRect());
      const left = heads[0]?.right ?? 0;
      const right = box.getBoundingClientRect().left + box.clientLeft + box.clientWidth;
      setHidden(heads.flatMap((head, index) => index > 0 && head.width <= right - left && (head.left < left - 1 || head.right > right + 1) ? [index] : []).join(","));
    };
    measure();
    box.addEventListener("scroll", measure, { passive: true });
    const observer = typeof ResizeObserver === "undefined" ? null : new ResizeObserver(measure);
    observer?.observe(box);
    return () => { box.removeEventListener("scroll", measure); observer?.disconnect(); };
  }, [columnCount]);
  return { scroller, hidden: new Set(hidden ? hidden.split(",").map(Number) : []) };
}

function AnswerTable({ table, copy }: { table: AnalysisAnswerTable; copy: Copy }) {
  const { scroller, hidden } = usePartlyHiddenColumns(table.columns.length);
  const cellClass = (index: number) => [table.columns[index]?.value && "numeric", hidden.has(index) && "partly-hidden"].filter(Boolean).join(" ") || undefined;
  const label = copy.answerListLabel(table.columns.filter((column) => column.value).map((column) => column.label).join(", "));
  return (
    <div className="answer-table">
      <div ref={scroller} className="ui-table-scroll" role="region" aria-label={label} tabIndex={0}>
        <table className="ui-table">
          <thead>
            <tr>
              {table.columns.map((column, index) => <th key={index} scope="col" className={cellClass(index)}>{column.label}</th>)}
            </tr>
          </thead>
          <tbody>
            {table.rows.map((row, rowIndex) => (
              <tr key={rowIndex}>
                {row.map((cell, index) => index === 0 && !table.columns[0].value
                  ? <th key={index} scope="row" title={cell}>{cell}</th>
                  : <td key={index} className={cellClass(index)} title={cell}>{cell}</td>)}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {table.more > 0 && <p className="answer-list-more">{copy.answerListMore(table.more)}</p>}
    </div>
  );
}

function AnswerList({ list, copy }: { list: AnalysisAnswerList; copy: Copy }) {
  const Tag = list.ranked ? "ol" : "ul";
  // 모든 줄이 한 격자의 열(번호·이름·값들)을 함께 쓰도록 값 열 수를 CSS 변수로 넘긴다.
  const style = { "--answer-value-count": String(Math.max(list.valueLabels.length, 1)) } as CSSProperties;
  return (
    <div className={`answer-list${list.ranked ? " ranked" : ""}`} style={style}>
      <div className="answer-list-row answer-list-head" aria-hidden="true">
        {list.ranked && <span />}
        <span />
        {list.valueLabels.map((label) => <span key={label} className="answer-list-value">{label}</span>)}
      </div>
      <Tag className="answer-list-items" aria-label={copy.answerListLabel(list.valueLabels.join(", "))}>
        {list.items.map((item, index) => (
          <li key={`${index}-${item.name}`} className="answer-list-row">
            {list.ranked && <span className="answer-list-rank" aria-hidden="true">{index + 1}</span>}
            <span className="answer-list-name" title={item.name}>{item.name}</span>
            {item.values.map((value, valueIndex) => (
              <span key={valueIndex} className="answer-list-value" title={list.valueLabels[valueIndex]}>{value}</span>
            ))}
          </li>
        ))}
      </Tag>
      {list.more > 0 && <p className="answer-list-more">{copy.answerListMore(list.more)}</p>}
    </div>
  );
}
