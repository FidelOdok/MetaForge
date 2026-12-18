import { describe, expect, it, vi } from 'vitest';
import { render, screen, within } from '../../../test/test-utils';
import type { DerivedProperties, LibraryComponent, PerformanceTable } from '../../../api/endpoints/library';

const derived: DerivedProperties = {
  ref: 'motor-2207',
  family: 'motor',
  derived: [
    {
      name: 'thrust_coefficient_kf',
      value: 2e-6,
      unit: 'N/(rad/s)^2',
      formula: 'thrust = kf * omega^2, least squares through the origin',
      points: 4,
      r2: 0.9991,
      inputs: { conditions: { prop: 'HQ 5x4.3x3' } },
    },
    {
      name: 'torque_constant',
      value: 0.004897,
      unit: 'N m/A',
      formula: 'Kt = 60 / (2 pi KV), the ideal BLDC relation',
      inputs: { spec: 'kv_rpm_per_v', value: 1950 },
    },
  ],
  note: 'Worked out here when read; not printed by the maker.',
};
vi.mock('../../../api/endpoints/library', () => ({
  getDerivedProperties: () => Promise.resolve(derived),
}));

import { DerivedValues, PerformanceTables, hasDerivable } from '../Performance';

const TABLE: PerformanceTable = {
  kind: 'motor_bench',
  title: 'Bench test',
  conditions: { prop: 'HQ 5x4.3x3', voltage_v: 16.8 },
  columns: ['throttle_pct', 'thrust_g', 'rpm'],
  rows: [
    [50, 620, 20000],
    [100, 1450, null],
  ],
  reading: 'read_from_image',
  source_kind: 'manufacturer_spec',
  source_ref: 'https://example.com/motor test report',
  needs_review: false,
  notes: '',
};

describe('PerformanceTables', () => {
  it('shows each table as printed, with its conditions, reading and source', () => {
    render(<PerformanceTables tables={[TABLE]} />);
    const table = screen.getByTestId('part-performance-0');
    const caption = within(table).getByText(/Bench test/);
    expect(caption.textContent).toContain('prop HQ 5x4.3x3');
    expect(caption.textContent).toContain('read from a table image');
    expect(within(table).getByRole('link', { name: 'manufacturer spec' })).toHaveAttribute(
      'href',
      'https://example.com/motor',
    );
    expect(within(table).getByText('Thrust (g)')).toBeInTheDocument();
    expect(within(table).getByText('1450')).toBeInTheDocument();
  });
});

describe('DerivedValues', () => {
  it('labels every value with how it was worked out', async () => {
    render(<DerivedValues name="motor-2207" />);
    const box = await screen.findByTestId('part-derived');
    expect(within(box).getByText('thrust coefficient kf')).toBeInTheDocument();
    expect(within(box).getByText(/least squares/)).toBeInTheDocument();
    expect(within(box).getByText(/R² 0.9991/)).toBeInTheDocument();
    expect(within(box).getByText('kv_rpm_per_v')).toBeInTheDocument();
    expect(within(box).getByText(/not printed by the maker/)).toBeInTheDocument();
  });
});

describe('hasDerivable', () => {
  it('needs a table or a KV', () => {
    const base = { specs: {} } as unknown as LibraryComponent;
    expect(hasDerivable(base)).toBe(false);
    expect(hasDerivable({ ...base, performance: [TABLE] })).toBe(true);
  });
});
