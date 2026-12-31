/**
 * Tests for the PrinterQueueWidget component.
 *
 * This is a compact widget that shows "Next in queue" with the first pending
 * item's name and a "+N" badge if there are more items. Returns null when empty.
 */

import { Profiler } from 'react';
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { act, render as renderBare, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter } from 'react-router-dom';
import { render } from '../utils';
import { PrinterQueueWidget } from '../../components/PrinterQueueWidget';
import { http, HttpResponse } from 'msw';
import { server } from '../mocks/server';
import { filterCompatibleQueueItems } from '../../utils/printer';

vi.mock('../../utils/printer', async (importOriginal) => {
  const original = await importOriginal<typeof import('../../utils/printer')>();
  return { ...original, filterCompatibleQueueItems: vi.fn(original.filterCompatibleQueueItems) };
});

const mockQueueItems = [
  {
    id: 1,
    printer_id: 1,
    archive_id: 1,
    position: 1,
    status: 'pending',
    archive_name: 'First Print',
    printer_name: 'X1 Carbon',
    print_time_seconds: 3600,
    scheduled_time: null,
  },
  {
    id: 2,
    printer_id: 1,
    archive_id: 2,
    position: 2,
    status: 'pending',
    archive_name: 'Second Print',
    printer_name: 'X1 Carbon',
    print_time_seconds: 7200,
    scheduled_time: null,
  },
];

describe('PrinterQueueWidget', () => {
  beforeEach(() => {
    server.use(
      http.get('/api/v1/queue/', ({ request }) => {
        const url = new URL(request.url);
        const printerId = url.searchParams.get('printer_id');
        if (printerId === '1') {
          return HttpResponse.json(mockQueueItems);
        }
        return HttpResponse.json([]);
      })
    );
  });

  describe('rendering', () => {
    it('shows next in queue label', async () => {
      render(<PrinterQueueWidget printerId={1} />);

      await waitFor(() => {
        expect(screen.getByText('Next in queue')).toBeInTheDocument();
      });
    });

    it('shows first pending item name', async () => {
      render(<PrinterQueueWidget printerId={1} />);

      await waitFor(() => {
        expect(screen.getByText('First Print')).toBeInTheDocument();
      });
    });

    it('shows additional items badge when multiple pending', async () => {
      render(<PrinterQueueWidget printerId={1} />);

      await waitFor(() => {
        // Shows "+1" badge since there are 2 items
        expect(screen.getByText('+1')).toBeInTheDocument();
      });
    });

    it('shows Waiting for unscheduled items', async () => {
      render(<PrinterQueueWidget printerId={1} />);

      await waitFor(() => {
        expect(screen.getByText('Waiting')).toBeInTheDocument();
      });
    });
  });

  describe('empty state', () => {
    it('renders nothing when no pending items', async () => {
      const { container } = render(<PrinterQueueWidget printerId={999} />);

      // Wait for query to resolve
      await waitFor(() => {
        // Widget returns null when empty, so container should have no visible widget
        expect(container.querySelector('a[href="/queue"]')).not.toBeInTheDocument();
      });
    });
  });

  describe('single item', () => {
    it('does not show badge when only one item', async () => {
      server.use(
        http.get('/api/v1/queue/', () => {
          return HttpResponse.json([mockQueueItems[0]]);
        })
      );

      render(<PrinterQueueWidget printerId={1} />);

      await waitFor(() => {
        expect(screen.getByText('First Print')).toBeInTheDocument();
      });

      // Should not have a "+N" badge
      expect(screen.queryByText(/^\+\d+$/)).not.toBeInTheDocument();
    });
  });

  describe('link behavior', () => {
    it('links to queue page', async () => {
      render(<PrinterQueueWidget printerId={1} />);

      await waitFor(() => {
        const link = screen.getByRole('link');
        expect(link).toHaveAttribute('href', '/queue');
      });
    });
  });

  describe('a job with alternatives (#3815)', () => {
    const job = {
      id: 7,
      printer_id: null,
      target_model: 'H3C',
      position: 1,
      status: 'pending',
      archive_name: 'Bracket',
      scheduled_time: null,
      required_filament_types: null,
      filament_overrides: null,
      variants: [
        { library_file_id: 1, filename: 'b_h3c.3mf', target_model: 'H3C', position: 0, clears_plate: false },
        { library_file_id: 2, filename: 'b_h2d.3mf', target_model: 'H2D', position: 1, clears_plate: false },
      ],
    };

    beforeEach(() => {
      server.use(http.get('/api/v1/queue/', () => HttpResponse.json([job])));
    });

    it('marks it as an alternative on a printer of the second model', async () => {
      render(<PrinterQueueWidget printerId={2} printerModel="H2D" />);
      expect(await screen.findByText('Alternative')).toBeInTheDocument();
      expect(screen.getByTitle(/First choice is H3C/)).toBeInTheDocument();
    });

    it('does not mark it on a printer of the first model', async () => {
      render(<PrinterQueueWidget printerId={1} printerModel="H3C" />);
      expect(await screen.findByText('Next in queue')).toBeInTheDocument();
      expect(screen.queryByText('Alternative')).not.toBeInTheDocument();
    });
  });

  // The card renders on every status message, and matching a farm's queue to the
  // loaded colours each time is the bulk of that work.
  describe('matching the queue to the loaded filament', () => {
    const job = (id: number, name: string, over: object) => ({
      id, printer_id: null, archive_id: id, position: id, status: 'pending', archive_name: name,
      print_time_seconds: 60, scheduled_time: null, required_filament_types: ['PETG'], ...over,
    });
    const wants = (color: string, tray_info_idx?: string) => ({
      filament_overrides: [{ slot_id: 1, type: 'PETG', color, tray_info_idx, force_color_match: true }],
    });
    const white = { loadedFilamentTypes: new Set(['PETG']), loadedFilaments: new Set(['PETG:ffffff']), loadedVariants: new Set(['PETG:ffffff:GFG02']) };
    const matches = vi.mocked(filterCompatibleQueueItems);

    const setup = async (items: object[]) => {
      const client = new QueryClient({ defaultOptions: { queries: { staleTime: Infinity, retry: false } } });
      for (const model of ['A1', 'P1S']) client.setQueryData(['queue', 1, 'pending', model], items);
      const ui = (props: object) => (
        <QueryClientProvider client={client}>
          <MemoryRouter><PrinterQueueWidget printerId={1} printerModel="A1" {...white} {...props} /></MemoryRouter>
        </QueryClientProvider>
      );
      matches.mockClear();
      const { rerender } = renderBare(ui({}));
      expect(matches).toHaveBeenCalledTimes(1);
      return { client, show: (props: object) => rerender(ui(props)) };
    };

    it('is not repeated when the card renders with nothing it depends on changed', async () => {
      const { show } = await setup([job(1, 'White part', wants('#FFFFFF'))]);
      show({});
      show({});
      expect(matches).toHaveBeenCalledTimes(1);
      expect(screen.getByText('White part')).toBeInTheDocument();
    });

    it('follows the loaded types, colours and variants', async () => {
      const { show } = await setup([
        job(1, 'Red part', wants('#C12E1F')),
        job(2, 'Other white', wants('#FFFFFF', 'GFG99')),
        job(3, 'White part', wants('#FFFFFF', 'GFG02')),
      ]);
      expect(screen.getByText('White part')).toBeInTheDocument();

      show({ loadedVariants: new Set(['PETG:ffffff:GFG99']) });
      expect(screen.getByText('Other white')).toBeInTheDocument();
      show({ loadedFilaments: new Set(['PETG:c12e1f']) });
      expect(screen.getByText('Red part')).toBeInTheDocument();
      show({ loadedFilamentTypes: new Set(['PLA']) });
      expect(screen.queryByText('Next in queue')).not.toBeInTheDocument();
      expect(matches).toHaveBeenCalledTimes(4);
    });

    it('follows the queue and the printer model', async () => {
      const variant = (target_model: string, position: number, color: string) => ({
        library_file_id: position, filename: `${target_model}.3mf`, target_model, position, clears_plate: false,
        required_filament_types: ['PETG'], ...wants(color),
      });
      const { client, show } = await setup([
        job(1, 'Two models', { variants: [variant('A1', 0, '#C12E1F'), variant('P1S', 1, '#FFFFFF')] }),
      ]);
      expect(screen.queryByText('Next in queue')).not.toBeInTheDocument();
      show({ printerModel: 'P1S' });
      expect(screen.getByText('Two models')).toBeInTheDocument();

      await act(async () => {
        client.setQueryData(['queue', 1, 'pending', 'P1S'], [job(2, 'New part', wants('#FFFFFF'))]);
        await new Promise((resolve) => setTimeout(resolve, 5));
      });
      expect(screen.getByText('New part')).toBeInTheDocument();
      expect(matches).toHaveBeenCalledTimes(3);
    });
  });

  describe('the planned time of the next job', () => {
    const job = (id: number, inMinutes: number | null) => ({
      id, printer_id: 1, archive_id: id, position: id, status: 'pending', archive_name: `Part ${id}`, print_time_seconds: 60,
      scheduled_time: inMinutes == null ? null : new Date(Date.now() + inMinutes * 60_000).toISOString(),
    });
    const matches = vi.mocked(filterCompatibleQueueItems);
    const renders = vi.fn();

    const setup = (items: () => object[]) => {
      vi.useFakeTimers({ toFake: ['Date', 'setInterval', 'clearInterval'] });
      // The 30 s poll never answers: nothing but the clock changes.
      server.use(http.get('/api/v1/queue/', () => new Promise<never>(() => {})));
      const client = new QueryClient({ defaultOptions: { queries: { staleTime: Infinity, retry: false } } });
      const put = (next: object[]) => client.setQueryData(['queue', 1, 'pending', 'A1'], next);
      put(items());
      renderBare(
        <QueryClientProvider client={client}>
          <MemoryRouter>
            <Profiler id="widget" onRender={renders}><PrinterQueueWidget printerId={1} printerModel="A1" /></Profiler>
          </MemoryRouter>
        </QueryClientProvider>,
      );
      matches.mockClear();
      renders.mockClear();
      return { put };
    };
    const act5 = (run: () => void) => act(async () => {
      run();
      await new Promise((resolve) => setTimeout(resolve, 5));
    });
    const pass = (minutes: number) => act5(() => vi.advanceTimersByTime(minutes * 60_000));

    afterEach(() => vi.useRealTimers());

    it('counts down on its own, without matching the queue again', async () => {
      setup(() => [job(1, 30.5), job(2, null)]);
      expect(screen.getByText('in 30m')).toBeInTheDocument();
      await pass(1);
      expect(screen.getByText('in 29m')).toBeInTheDocument();
      await pass(19);
      expect(screen.getByText('in 10m')).toBeInTheDocument();
      expect(matches).not.toHaveBeenCalled();
    });

    it('is the only thing that needs the clock: a job without one renders nothing again', async () => {
      // The second job's time is not shown.
      const { put } = setup(() => [job(1, null), job(2, 30.5)]);
      await pass(3);
      expect(renders).not.toHaveBeenCalled();

      await act5(() => put([job(3, 30.5)]));
      expect(screen.getByText('in 30m')).toBeInTheDocument();
      await pass(3);
      expect(screen.getByText('in 27m')).toBeInTheDocument();

      await act5(() => put([job(4, null)]));
      renders.mockClear();
      await pass(3);
      expect(renders).not.toHaveBeenCalled();
      await act5(() => put([]));
      renders.mockClear();
      await pass(3);
      expect(renders).not.toHaveBeenCalled();
    });
  });
});
