/**
 * 이름(컬럼 등 데이터가 정하는 글)으로 묶은 값을 읽는다. 객체는 `constructor`, `toString` 같은 이름에 물려받은 것을 돌려주므로,
 * 이름을 AIDA가 정하지 않은 묶음은 `record[name]`이 아니라 이것으로 읽는다.
 */
export function ownValue<T>(record: Readonly<Record<string, T>> | null | undefined, name: string): T | undefined {
  return record && Object.hasOwn(record, name) ? record[name] : undefined;
}
