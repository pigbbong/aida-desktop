import type { ReactNode } from "react";
import { displayValue, isMissingValue } from "../../lib/format";
import { ChevronLeft, ChevronRight } from "./icons";

export type DataTableColumn = {
  key: string;
  label: string;
  /** 사용자용 타입 라벨. 알 수 없는 타입은 생략한다(ui-foundation §9.1). */
  typeLabel?: string | null;
  /** 숫자로 오른쪽 정렬. 생략하면 페이지 값에서 추론한다(예: 알 수 없는 컬럼 타입). */
  numeric?: boolean;
};

type Props = {
  columns: DataTableColumn[];
  /** 행마다 배열 하나, 컬럼 순서대로. */
  rows: ReadonlyArray<ReadonlyArray<unknown>>;
  ariaLabel: string;
  /** 제한된 높이 대신 고정 view의 남은 높이만큼 늘어난다. */
  fill?: boolean;
  /** 범위 텍스트와 페이지 이동을 표 바로 아래에 한 번 보여 준다. */
  footer?: ReactNode;
  empty?: ReactNode;
};

/**
 * 고정 header와 내부 스크롤이 있는 제한된 표. 긴 값은
 * 한 줄로 자르고 tooltip으로 전체를 보여 준다.
 */
export function DataTable({ columns, rows, ariaLabel, fill = false, footer, empty }: Props) {
  const numericColumns = columns.map((column, index) => column.numeric ?? (
    rows.some((row) => isNumericValue(row[index]))
    && rows.every((row) => isMissingValue(row[index]) || isNumericValue(row[index]))
  ));

  return (
    <div className={`ui-table-frame${fill ? " fill" : ""}`}>
      <div className="ui-table-scroll" role="region" aria-label={ariaLabel} tabIndex={0}>
        <table className="ui-table">
          <thead>
            <tr>
              {columns.map((column, index) => (
                <th key={column.key} scope="col" className={numericColumns[index] ? "numeric" : undefined} title={column.label}>
                  {column.label}
                  {column.typeLabel && <span className="ui-table-type">{column.typeLabel}</span>}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {rows.map((row, rowIndex) => (
              <tr key={rowIndex}>
                {columns.map((column, index) => {
                  const value = row[index];
                  const text = displayValue(value);
                  const classes = [numericColumns[index] ? "numeric" : "", isMissingValue(value) ? "null" : ""].filter(Boolean).join(" ");
                  return <td key={column.key} className={classes || undefined} title={text}>{text}</td>;
                })}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {rows.length === 0 && empty}
      {footer && <div className="ui-table-footer">{footer}</div>}
    </div>
  );
}

// 미리 보기 값은 텍스트로 온다. 평범한 소수도 숫자로 정렬한다.
const NUMERIC_TEXT = /^-?\d+(\.\d+)?$/;

function isNumericValue(value: unknown): boolean {
  return typeof value === "number" || (typeof value === "string" && NUMERIC_TEXT.test(value.trim()));
}

const PAGE_WINDOW = 10;

/** 이전/다음 묶음 컨트롤이 있는 10개 단위 번호 페이지. */
export function Pagination({ page, totalPages, label, previousLabel, nextLabel, onChange }: {
  page: number;
  totalPages: number;
  label: string;
  previousLabel: string;
  nextLabel: string;
  onChange: (page: number) => void;
}) {
  if (totalPages <= 1) return null;
  const windowStart = Math.floor(page / PAGE_WINDOW) * PAGE_WINDOW;
  const pages = Array.from({ length: Math.min(PAGE_WINDOW, totalPages - windowStart) }, (_, index) => windowStart + index);
  return (
    <nav className="ui-pagination" aria-label={label}>
      {windowStart > 0 && (
        <button type="button" className="ui-page-button" aria-label={previousLabel} title={previousLabel} onClick={() => onChange(Math.max(0, windowStart - PAGE_WINDOW))}>
          <ChevronLeft size={16} aria-hidden="true" />
        </button>
      )}
      {pages.map((pageNumber) => (
        <button
          key={pageNumber}
          type="button"
          className="ui-page-button"
          aria-current={pageNumber === page ? "page" : undefined}
          onClick={() => onChange(pageNumber)}
        >
          {pageNumber + 1}
        </button>
      ))}
      {windowStart + PAGE_WINDOW < totalPages && (
        <button type="button" className="ui-page-button" aria-label={nextLabel} title={nextLabel} onClick={() => onChange(Math.min(totalPages - 1, windowStart + PAGE_WINDOW))}>
          <ChevronRight size={16} aria-hidden="true" />
        </button>
      )}
    </nav>
  );
}
