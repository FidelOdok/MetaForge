import { describe, expect, it } from 'vitest';
import { fireEvent, render, screen, within } from '../../../test/test-utils';
import type { LibraryReference } from '../../../api/endpoints/library';
import { ReferenceTab, headingOf } from '../ReferenceTab';

const base = { shared: true, specs: {}, clauses: [], notes: '', version: 1, source_kind: 'standard' };

const PART107: LibraryReference = {
  ...base,
  id: 'sd_1',
  name: 'faa_part_107',
  title: 'Small Unmanned Aircraft Systems',
  kind: 'standard',
  family: 'regulation',
  fields: {
    designation: '14 CFR Part 107',
    publisher: 'FAA',
    status: 'current',
    access: 'free',
    url: 'https://www.ecfr.gov/current/title-14/part-107',
  },
  clauses: [{ id: '107.29', title: 'Operation at night', summary: 'Needs anti-collision lighting.' }],
  source_ref: 'eCFR, read 2026-12-19',
};
const F3411: LibraryReference = {
  ...base,
  id: 'sd_2',
  name: 'astm_f3411',
  title: 'Remote ID and Tracking',
  kind: 'standard',
  family: 'aviation',
  fields: { designation: 'ASTM F3411-22a', publisher: 'ASTM', status: 'current', access: 'paid' },
  source_ref: 'ASTM catalogue',
};
const TUBE: LibraryReference = {
  ...base,
  id: 'sk_1',
  name: 'cf_tube',
  title: 'Carbon tube 10 x 8 mm',
  kind: 'stock',
  family: 'tube',
  fields: { material: 'carbon fibre', mpn: '' },
  specs: {
    outer_diameter_mm: {
      value: 10,
      unit: 'mm',
      source_kind: 'supplier',
      source_ref: 'shop',
      needs_review: false,
    },
  },
  source_kind: 'supplier',
  source_ref: 'shop page',
};

describe('ReferenceTab', () => {
  it('leads a standard with its designation and lists every entry', () => {
    render(<ReferenceTab kind="standard" entries={[F3411, PART107]} />);
    expect(headingOf(PART107)).toBe('14 CFR Part 107: Small Unmanned Aircraft Systems');
    expect(screen.getByText(/14 CFR Part 107: Small Unmanned/)).toBeInTheDocument();
    expect(screen.getByText(/ASTM F3411-22a: Remote ID/)).toBeInTheDocument();
  });

  it('filters by family and by text', () => {
    render(<ReferenceTab kind="standard" entries={[F3411, PART107]} />);
    const chips = screen.getByRole('group', { name: 'Domain' });
    fireEvent.click(within(chips).getByRole('button', { name: /Aviation/ }));
    expect(screen.queryByText(/14 CFR Part 107: Small/)).not.toBeInTheDocument();
    fireEvent.click(within(chips).getByRole('button', { name: 'All' }));
    fireEvent.change(screen.getByRole('searchbox', { name: 'Search standard' }), {
      target: { value: 'faa' },
    });
    expect(screen.getByText(/14 CFR Part 107: Small/)).toBeInTheDocument();
    expect(screen.queryByText(/ASTM F3411-22a: Remote/)).not.toBeInTheDocument();
  });

  it('opens the focused entry with its fields, link, clauses and source', () => {
    render(<ReferenceTab kind="standard" entries={[F3411, PART107]} focus="faa_part_107" />);
    const entry = document.getElementById('ref-standard-faa_part_107') as HTMLElement;
    expect(entry).toHaveAttribute('open');
    expect(document.getElementById('ref-standard-astm_f3411')).not.toHaveAttribute('open');
    const fields = within(entry).getByTestId('reference-fields');
    expect(within(fields).getByText('Publisher')).toBeInTheDocument();
    const link = within(fields).getByRole('link');
    expect(link).toHaveAttribute('href', 'https://www.ecfr.gov/current/title-14/part-107');
    expect(within(within(entry).getByTestId('reference-clauses')).getByText(/107.29/)).toBeInTheDocument();
    expect(within(entry).getByText(/Source: standard · eCFR, read 2026-12-19/)).toBeInTheDocument();
  });

  it('shows sourced specs and skips empty fields', () => {
    render(<ReferenceTab kind="stock" entries={[TUBE]} focus="cf_tube" />);
    const specs = screen.getByTestId('reference-specs');
    expect(within(specs).getByText('Outer diameter')).toBeInTheDocument();
    expect(within(specs).getByText('10 mm')).toBeInTheDocument();
    expect(within(specs).getByText('supplier')).toBeInTheDocument();
    expect(within(screen.getByTestId('reference-fields')).queryByText('Mpn')).not.toBeInTheDocument();
  });

  it('says how to add one when the kind is empty', () => {
    render(<ReferenceTab kind="tool" entries={[]} />);
    expect(screen.getByText(/library.register_tool/)).toBeInTheDocument();
  });
});
