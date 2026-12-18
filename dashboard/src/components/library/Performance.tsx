/**
 * A part's performance tables and the values worked out from them (FORGE-936).
 *
 * The tables are shown as the source printed them, with how they were read (a table image,
 * a plotted curve, a figure the source computed). Derived values come from the gateway's
 * derived route on every view and are labelled as derived, with their formula and fit.
 */
import { useQuery } from '@tanstack/react-query';
import {
  getDerivedProperties,
  type DerivedValue,
  type LibraryComponent,
  type PerformanceTable,
} from '../../api/endpoints/library';

const KIND_TITLE: Record<PerformanceTable['kind'], string> = {
  motor_bench: 'Bench test',
  prop_coefficients: 'Propeller coefficients',
  battery_discharge: 'Discharge',
};
const READING: Record<PerformanceTable['reading'], string> = {
  as_printed: 'as printed',
  read_from_image: 'read from a table image',
  read_off_plot: 'read off a plotted curve',
  computed_by_source: 'computed by the source, not measured',
};
const COLUMN: Record<string, string> = {
  throttle_pct: 'Throttle (%)',
  voltage_v: 'Voltage (V)',
  thrust_g: 'Thrust (g)',
  current_a: 'Current (A)',
  power_w: 'Power (W)',
  rpm: 'RPM',
  torque_nm: 'Torque (N·m)',
  efficiency_g_per_w: 'g/W',
  temp_c: 'Temp (°C)',
  advance_ratio_j: 'J',
  ct: 'Ct',
  cp: 'Cp',
  eta: 'η',
  thrust_n: 'Thrust (N)',
  c_rate: 'C rate',
  capacity_mah: 'Capacity (mAh)',
  capacity_pct: 'Capacity (%)',
};

function sourceLink(ref: string): string | undefined {
  const first = ref.split(' ')[0] ?? '';
  return first.startsWith('http') ? first : undefined;
}

function conditionsText(c: Record<string, string | number>): string {
  return Object.entries(c)
    .map(([k, v]) => `${k.replace(/_/g, ' ')} ${v}`)
    .join(' · ');
}

export function PerformanceTables({ tables }: { tables: PerformanceTable[] }) {
  return (
    <div className="mf-part-performance" data-testid="part-performance">
      {tables.map((t, i) => {
        const link = sourceLink(t.source_ref);
        return (
          <div key={`${t.kind}-${i}`} className="mf-part-performance-table" style={{ maxHeight: 360, overflow: 'auto' }}>
            <table className="mf-library-table" data-testid={`part-performance-${i}`}>
              <caption>
                {t.title || KIND_TITLE[t.kind]}
                {Object.keys(t.conditions).length > 0 && ` · ${conditionsText(t.conditions)}`}
                {' · '}
                {READING[t.reading]}
                {' · '}
                {link ? (
                  <a href={link} target="_blank" rel="noopener noreferrer">
                    {t.source_kind.replace(/_/g, ' ')}
                  </a>
                ) : (
                  t.source_kind.replace(/_/g, ' ')
                )}
              </caption>
              <thead>
                <tr>
                  {t.columns.map((c) => (
                    <th key={c} scope="col">
                      {COLUMN[c] ?? c}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {t.rows.map((r, j) => (
                  <tr key={j}>
                    {r.map((v, k) => (
                      <td key={k} className="font-mono">
                        {v === null || v === undefined ? '' : String(v)}
                      </td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
            {t.notes && <p className="mf-library-muted">{t.notes}</p>}
          </div>
        );
      })}
    </div>
  );
}

function fmt(v: number): string {
  return Math.abs(v) !== 0 && (Math.abs(v) < 1e-3 || Math.abs(v) >= 1e5) ? v.toExponential(3) : String(+v.toPrecision(4));
}

/** Whether a part has anything to derive from: performance tables or a KV. */
export function hasDerivable(part: LibraryComponent): boolean {
  return Boolean(part.performance?.length || part.specs?.kv_rpm_per_v);
}

export function DerivedValues({ name }: { name: string }) {
  const q = useQuery({
    queryKey: ['library-derived', name],
    queryFn: () => getDerivedProperties(name),
    staleTime: 60_000,
  });
  if (q.isLoading) return <p className="mf-library-muted">Working out…</p>;
  if (q.isError || !q.data) return <p className="mf-library-muted">Derived values could not be read.</p>;
  if (!q.data.derived.length) return <p className="mf-library-muted">Nothing to work out: no table with the figures a fit needs.</p>;
  return (
    <div data-testid="part-derived">
      <table className="mf-library-table">
        <thead>
          <tr>
            <th scope="col">Value</th>
            <th scope="col">Result</th>
            <th scope="col">How</th>
            <th scope="col">Fit</th>
            <th scope="col">From</th>
          </tr>
        </thead>
        <tbody>
          {q.data.derived.map((d: DerivedValue, i) => (
            <tr key={`${d.name}-${i}`}>
              <td>{d.name.replace(/_/g, ' ')}</td>
              <td className="font-mono">
                {fmt(d.value)} {d.unit}
              </td>
              <td className="mf-library-muted">{d.formula}</td>
              <td className="font-mono">
                {d.points !== undefined ? `${d.points} pts` : ''}
                {d.r2 !== undefined ? ` · R² ${d.r2.toFixed(4)}` : ''}
              </td>
              <td className="mf-library-muted">
                {'spec' in d.inputs
                  ? String(d.inputs.spec)
                  : conditionsText((d.inputs.conditions as Record<string, string | number>) ?? {})}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      <p className="mf-library-muted">{q.data.note}</p>
    </div>
  );
}
