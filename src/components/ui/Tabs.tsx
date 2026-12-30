/** View header에 보이는 view 전환기(ui-foundation §3). */
export function Tabs<T extends string>({ label, items, current, disabled, onSelect }: {
  label: string;
  items: ReadonlyArray<{ id: T; label: string }>;
  current: T;
  disabled?: boolean;
  onSelect: (id: T) => void;
}) {
  return (
    <nav className="ui-tabs" aria-label={label}>
      {items.map((item) => (
        <button
          key={item.id}
          type="button"
          className="ui-tab"
          disabled={disabled}
          aria-current={item.id === current ? "page" : undefined}
          onClick={() => onSelect(item.id)}
        >
          {item.label}
        </button>
      ))}
    </nav>
  );
}
