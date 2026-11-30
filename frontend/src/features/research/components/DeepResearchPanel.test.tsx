import { fireEvent, render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { researchApi } from '../api';
import type { Run } from '../types';
import { DeepResearchPanel } from './DeepResearchPanel';

vi.mock('../api', () => ({
  researchApi: {
    runs: vi.fn(),
    run: vi.fn(),
    events: vi.fn(),
    runResearch: vi.fn(),
    cancelRun: vi.fn(),
  },
}));

const quickRun: Run = {
  run_id: 'quick-1',
  symbol: 'AAPL',
  status: 'incomplete',
  model_id: 'iq3_s',
  strategy: 'single',
  mode: 'live',
  started_at: '2026-11-30T03:00:00Z',
  finished_at: '2026-11-30T03:02:00Z',
  latency_seconds: 120,
  stages: [{ stage: 'report', attempt: 1, status: 'complete', validation_errors: [] }],
  evidence: [],
  calculations: [],
  report: `# AAPL — Quick Research Brief\n\n## TL;DR\n\n> **TL;DR:** Quick brief summary.`,
  gaps: ['Consensus unavailable'],
};

const deepRun: Run = {
  run_id: 'deep-1',
  symbol: 'AAPL',
  status: 'incomplete',
  model_id: 'iq3_s',
  strategy: 'multi',
  mode: 'live',
  started_at: '2026-11-30T02:00:00Z',
  finished_at: '2026-11-30T02:10:00Z',
  latency_seconds: 600,
  stages: [
    { stage: 'profile', attempt: 1, status: 'complete', validation_errors: [] },
    { stage: 'financials', attempt: 1, status: 'complete', validation_errors: [] },
    { stage: 'estimates', attempt: 1, status: 'complete', validation_errors: [] },
    { stage: 'valuation', attempt: 1, status: 'complete', validation_errors: [] },
    { stage: 'risk', attempt: 1, status: 'complete', validation_errors: [] },
    { stage: 'report', attempt: 1, status: 'complete', validation_errors: [] },
  ],
  evidence: [],
  calculations: [],
  report: `# AAPL — Research Brief\n\n## TL;DR\n\n> **TL;DR:** Deep brief summary.`,
  gaps: ['Consensus unavailable'],
};

describe('DeepResearchPanel mode switching', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(researchApi.events).mockResolvedValue([]);
  });

  it('switches immediately from a Quick run to the empty Deep Research view when changed', async () => {
    vi.mocked(researchApi.runs).mockResolvedValue([quickRun]);
    vi.mocked(researchApi.run).mockResolvedValue(quickRun);

    render(
      <MemoryRouter>
        <DeepResearchPanel symbol="AAPL" />
      </MemoryRouter>,
    );

    expect(await screen.findByText('Quick brief summary.')).toBeInTheDocument();
    expect(screen.getByRole('combobox', { name: 'Research mode' })).toHaveValue('single');
    expect(screen.getByLabelText('Quick research stage progress')).toBeInTheDocument();

    fireEvent.change(screen.getByRole('combobox', { name: 'Research mode' }), {
      target: { value: 'multi' },
    });

    expect(screen.queryByText('Quick brief summary.')).not.toBeInTheDocument();
    expect(screen.getByText(/No Deep Research run yet for AAPL/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Run Deep Research' })).toBeEnabled();

    fireEvent.change(screen.getByRole('combobox', { name: 'Research mode' }), {
      target: { value: 'single' },
    });

    expect(await screen.findByText('Quick brief summary.')).toBeInTheDocument();
  });

  it('switches immediately between saved Quick and Deep reports without pressing Run', async () => {
    vi.mocked(researchApi.runs).mockResolvedValue([quickRun, deepRun]);
    vi.mocked(researchApi.run).mockImplementation(async (id) =>
      id === quickRun.run_id ? quickRun : deepRun,
    );

    render(
      <MemoryRouter>
        <DeepResearchPanel symbol="AAPL" />
      </MemoryRouter>,
    );

    expect(await screen.findByText('Quick brief summary.')).toBeInTheDocument();
    expect(screen.getByLabelText('Quick research stage progress')).toBeInTheDocument();

    fireEvent.change(screen.getByRole('combobox', { name: 'Research mode' }), {
      target: { value: 'multi' },
    });

    expect(await screen.findByText('Deep brief summary.')).toBeInTheDocument();
    expect(screen.getByLabelText('Research stage progress')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Run Deep Research' })).toBeEnabled();
  });
});
