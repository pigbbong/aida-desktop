import { useMemo, useState } from "react";
import { Button, Copy as CopyIcon, Disclosure } from "../../components/ui";
import { engineName, type ExecutedQuery } from "./aggregationQuery";
import type { Copy } from "./i18n";
import { formatQuery } from "./queryFormat";

/**
 * "집계 쿼리" 여닫이. 늘 보이고 기본은 닫혀 있다.
 * 열면 답을 만든 질의를 엔진별로 줄바꿈·들여쓰기해 보여 준다(queryFormat.ts, 내용은 엔진이 받은 그대로).
 * 상세 결과표는 따로 "상세 결과표" 여닫이에 있다.
 */
export function AggregationDetail({ queries, copy }: { queries: ExecutedQuery[]; copy: Copy }) {
  if (queries.length === 0) return null;
  return (
    <Disclosure summary={copy.aggregationDetail} className="aggregation-detail">
      {queries.map((query, index) => <QueryBlock key={index} query={query} copy={copy} />)}
    </Disclosure>
  );
}

function QueryBlock({ query, copy }: { query: ExecutedQuery; copy: Copy }) {
  const [copied, setCopied] = useState<boolean | null>(null);
  const engine = engineName(query.engine);
  const title = copy.executedQuery(engine);
  // 보이는 글과 복사하는 글을 같게 한다(줄바꿈·들여쓰기만 다르고 질의 내용은 같다).
  const shown = useMemo(() => formatQuery(query), [query]);
  const copyQuery = async () => {
    try {
      await navigator.clipboard.writeText(shown);
      setCopied(true);
    } catch {
      setCopied(false);
    }
  };
  return (
    <section className="executed-query" aria-label={title}>
      <div className="executed-query-header">
        <span className="executed-query-title">{title}</span>
        <Button variant="ghost" icon={CopyIcon} onClick={() => void copyQuery()}>{copy.copyQuery}</Button>
        <span className="executed-query-status" role="status">{copied === true ? copy.queryCopied : copied === false ? copy.queryCopyFailed : ""}</span>
      </div>
      <pre className="executed-query-text"><code>{shown}</code></pre>
    </section>
  );
}
