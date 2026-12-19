import { useEffect, useMemo, useState } from 'react';
import { ExternalLink, Search } from 'lucide-react';
import { OwnerBadge, OwnerNote } from './Ownership';
import type { LibraryReference, ReferenceKind } from '../../api/endpoints/library';

/** The family field each reference kind uses, and what to call it (FORGE-445). */
export const REFERENCE_FAMILY: Record<ReferenceKind, string> = {
  stock: 'Form',
  standard: 'Domain',
  software: 'Category',
  tool: 'Category',
  consumable: 'Family',
};

/** Fields shown first, in this order; the rest follow alphabetically. */
const FIRST: Record<ReferenceKind, string[]> = {
  stock: ['material', 'manufacturer', 'supplier', 'mpn', 'product_url'],
  standard: ['designation', 'publisher', 'edition', 'status', 'access', 'jurisdiction', 'url'],
  software: [
    'summary',
    'licence',
    'licence_note',
    'status',
    'last_activity',
    'maintainer',
    'latest_release',
    'release_date',
    'repository_url',
    'homepage',
    'protocols',
    'supported_hardware',
    'languages',
  ],
  tool: ['manufacturer', 'mpn', 'works_with', 'product_url'],
  consumable: ['manufacturer', 'mpn', 'chemistry', 'package', 'datasheet_url', 'product_url'],
};

/** A spec's unit-bearing key without its unit suffix: thickness_mm -> thickness. */
const UNIT_SUFFIX = /_(mm|g|g_per_m|g_per_m2|n|nm|a|v|w|pct|awg|mm2|c|min|cps|w_mk|kv_mm|mpa|m|ml)$/;

function words(text: string): string {
  const out = text.replace(/_/g, ' ');
  return out.charAt(0).toUpperCase() + out.slice(1);
}

function isLink(key: string, value: string): boolean {
  return (key.endsWith('url') || key === 'homepage') && value.startsWith('https://');
}

/** The heading: a standard leads with its designation, a part with its maker and MPN. */
export function headingOf(entry: LibraryReference): string {
  const f = entry.fields;
  const designation = typeof f.designation === 'string' ? f.designation : '';
  if (designation) return `${designation}: ${entry.title}`;
  return entry.title || entry.name;
}

function FieldRows({ entry }: { entry: LibraryReference }) {
  const order = FIRST[entry.kind];
  const keys = Object.keys(entry.fields).sort((a, b) => {
    const ia = order.indexOf(a);
    const ib = order.indexOf(b);
    return (ia < 0 ? 99 : ia) - (ib < 0 ? 99 : ib) || a.localeCompare(b);
  });
  const rows: Array<[string, string | string[]]> = [];
  for (const k of keys) {
    const v = entry.fields[k];
    if (v !== undefined && (Array.isArray(v) ? v.length > 0 : Boolean(v))) rows.push([k, v]);
  }
  if (rows.length === 0) return null;
  return (
    <table className="mf-library-table" data-testid="reference-fields">
      <tbody>
        {rows.map(([key, value]) => (
          <tr key={key}>
            <td>{words(key)}</td>
            <td>
              {Array.isArray(value) ? (
                value.join(', ')
              ) : isLink(key, value) ? (
                <a className="mf-library-link" href={value} target="_blank" rel="noopener noreferrer">
                  {value.replace(/^https:\/\//, '')} <ExternalLink size={11} aria-hidden="true" />
                </a>
              ) : (
                value
              )}
            </td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

function SpecRows({ entry }: { entry: LibraryReference }) {
  const specs = Object.entries(entry.specs || {});
  if (specs.length === 0) return null;
  return (
    <table className="mf-library-table" data-testid="reference-specs">
      <tbody>
        {specs.map(([key, s]) => (
          <tr key={key}>
            <td>{words(key.replace(UNIT_SUFFIX, ''))}</td>
            <td className="font-mono">
              {s.value} {s.unit}
            </td>
            <td className="mf-library-muted">
              {s.source_kind.replace(/_/g, ' ')}
              {s.needs_review ? ' · review' : ''}
            </td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

function Clauses({ entry }: { entry: LibraryReference }) {
  if (!entry.clauses?.length) return null;
  return (
    <div data-testid="reference-clauses">
      <p className="mf-library-muted">
        {entry.clauses.length} clause{entry.clauses.length === 1 ? '' : 's'}, summarised in our own words
      </p>
      <ul className="mf-library-clauses">
        {entry.clauses.map((c) => (
          <li key={c.id}>
            <strong>
              {c.id} {c.title}
            </strong>
            <span>{c.summary}</span>
          </li>
        ))}
      </ul>
    </div>
  );
}

/** One reference kind (stock, standards, software or tools): filter by family, open an entry. */
export function ReferenceTab({
  kind,
  entries,
  focus,
}: {
  kind: ReferenceKind;
  entries: LibraryReference[];
  /** The name a search result asked to open. */
  focus?: string | null;
}) {
  const [family, setFamily] = useState('');
  const [query, setQuery] = useState('');
  const families = useMemo(() => {
    const counts = new Map<string, number>();
    for (const e of entries) counts.set(e.family, (counts.get(e.family) ?? 0) + 1);
    return [...counts.entries()].sort((a, b) => b[1] - a[1] || a[0].localeCompare(b[0]));
  }, [entries]);
  const shown = useMemo(() => {
    const q = query.toLowerCase().split(/\s+/).filter(Boolean);
    return entries
      .filter((e) => !family || e.family === family)
      .filter((e) => {
        if (q.length === 0) return true;
        const hay = `${e.name} ${e.title} ${JSON.stringify(e.fields)} ${e.notes}`.toLowerCase();
        return q.every((w) => hay.includes(w));
      })
      .sort((a, b) => headingOf(a).localeCompare(headingOf(b)));
  }, [entries, family, query]);

  // A search result opens its entry; bring it into view.
  useEffect(() => {
    if (!focus) return;
    document.getElementById(`ref-${kind}-${focus}`)?.scrollIntoView?.({ block: 'start' });
  }, [focus, kind]);

  if (entries.length === 0) {
    return (
      <p className="mf-library-muted" data-testid={`library-${kind}`}>
        No entries yet. Register one with the library.register_{kind} tool.
      </p>
    );
  }
  return (
    <div data-testid={`library-${kind}`}>
      <div className="mf-library-toolbar">
        <label className="mf-library-search">
          <Search size={14} aria-hidden="true" />
          <input
            type="search"
            aria-label={`Search ${kind}`}
            placeholder="Search names, makers, fields"
            value={query}
            onChange={(e) => setQuery(e.target.value)}
          />
        </label>
        <div className="mf-library-chips" role="group" aria-label={REFERENCE_FAMILY[kind]}>
          <button type="button" className="mf-library-chip" aria-pressed={family === ''} onClick={() => setFamily('')}>
            All
          </button>
          {families.map(([f, n]) => (
            <button
              key={f}
              type="button"
              className="mf-library-chip"
              aria-pressed={family === f}
              onClick={() => setFamily(family === f ? '' : f)}
            >
              {words(f)} <span className="mf-library-count">{n}</span>
            </button>
          ))}
        </div>
      </div>
      <div className="mf-library-cards">
        {shown.map((e) => (
          <details key={e.id} id={`ref-${kind}-${e.name}`} className="mf-library-section" open={focus === e.name}>
            <summary>
              {headingOf(e)} <OwnerBadge shared={e.shared} />
              <span className="mf-library-muted"> · {words(e.family)}</span>
            </summary>
            <div className="mf-library-section-body">
              <OwnerNote shared={e.shared} />
              <FieldRows entry={e} />
              <SpecRows entry={e} />
              <Clauses entry={e} />
              <p className="mf-library-muted">
                Source: {e.source_kind.replace(/_/g, ' ')}
                {e.source_ref ? ` · ${e.source_ref}` : ''}
              </p>
              {e.notes && <pre className="mf-library-notes">{e.notes}</pre>}
            </div>
          </details>
        ))}
        {shown.length === 0 && <p className="mf-library-muted">Nothing matches.</p>}
      </div>
    </div>
  );
}
