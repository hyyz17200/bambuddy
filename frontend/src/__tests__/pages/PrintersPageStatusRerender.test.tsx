/**
 * One status message redraws one printer card, not the whole Printers page.
 *
 * The page sorts, filters and groups by cached printer status, and used to
 * render itself (and with it every card) on each write to that cache. On a
 * farm that was every card, several times a second, for a nozzle temperature.
 * It now renders only when something those views read has changed.
 *
 * The messages go through the real useWebSocket, as a hidden tab gets them:
 * written straight to the cache (#2754).
 */
import type { ReactNode } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter } from 'react-router-dom';
import { http, HttpResponse } from 'msw';
import { server } from '../mocks/server';
import { batchesSettled } from '../../api/batch';
import { AuthProvider } from '../../contexts/AuthContext';
import { EmbeddedCameraProvider } from '../../contexts/EmbeddedCameraContext';
import { ThemeProvider } from '../../contexts/ThemeContext';
import { ToastProvider } from '../../contexts/ToastContext';
import { useWebSocket } from '../../hooks/useWebSocket';
import { PrintersPage } from '../../pages/PrintersPage';
import { setColorCatalog } from '../../utils/colors';
import { formatETA } from '../../utils/date';
import { filterCompatibleQueueItems } from '../../utils/printer';

vi.mock('../../utils/printer', async (importOriginal) => {
  const original = await importOriginal<typeof import('../../utils/printer')>();
  return { ...original, filterCompatibleQueueItems: vi.fn(original.filterCompatibleQueueItems) };
});

// Every card calls this hook once per render with its printer's id, and
// nothing else on the page does, so it counts card renders.
const cardRenders = vi.hoisted(() => [] as number[]);
vi.mock('../../utils/externalSlot', async (importOriginal) => {
  const original = await importOriginal<typeof import('../../utils/externalSlot')>();
  return {
    ...original,
    useExternalSlots: (id: number) => {
      cardRenders.push(id);
      return original.useExternalSlots(id);
    },
  };
});

type Status = Record<string, unknown>;

const printer = (id: number) => ({
  id,
  name: `Printer ${String(id).padStart(2, '0')}`,
  ip_address: `192.168.1.${100 + id}`,
  serial_number: `01P00A0000000${100 + id}`,
  access_code: '12345678',
  model: 'A1',
  enabled: true,
  is_active: true,
  nozzle_diameter: 0.4,
  nozzle_type: 'stainless_steel',
  location: null,
  auto_archive: true,
  created_at: '2024-01-01T00:00:00Z',
  updated_at: '2024-01-01T00:00:00Z',
});

const running = (id: number, over: Status = {}): Status => ({
  id,
  name: `Printer ${id}`,
  connected: true,
  state: 'RUNNING',
  progress: 10,
  layer_num: 1,
  total_layers: 100,
  temperatures: { nozzle: 250, bed: 70 },
  remaining_time: 100 + id,
  wifi_signal: -50,
  awaiting_plate_clear: false,
  hms_errors: [],
  vt_tray: [],
  ams: [{ id: 0, humidity: 3, temp: 25, tray: [{ id: 0, tray_type: 'PETG', tray_color: 'FFFFFFFF', tray_info_idx: 'GFG99' }] }],
  ...over,
});

// A fault that counts (it has text), and one that doesn't (it has none).
const knownFault = { attr: 0x0700, code: '0x8011', severity: 2, description: 'AMS filament ran out.' };
const unknownFault = { attr: 0x0c00, code: '0x001b', severity: 2 };

let store: Map<string, string>;
let client: QueryClient;
let receive: ((message: unknown) => void) | undefined;

function Socket() {
  useWebSocket();
  return null;
}

function Providers({ children }: { children: ReactNode }) {
  return (
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <AuthProvider>
          <ThemeProvider>
            <ToastProvider>
              <EmbeddedCameraProvider>
                <Socket />
                {children}
              </EmbeddedCameraProvider>
            </ToastProvider>
          </ThemeProvider>
        </AuthProvider>
      </MemoryRouter>
    </QueryClientProvider>
  );
}

const cardOrder = () => [...document.querySelectorAll('[id^="printer-card-"]')].map((el) => Number(el.id.slice(13)));

/** A status message for one printer, as the server sends it, and what it redrew. */
const send = async (id: number, data: Status) => {
  cardRenders.length = 0;
  await act(async () => {
    receive!({ type: 'printer_status', printer_id: id, data });
    // React Query tells its observers on a zero timer.
    await new Promise((resolve) => setTimeout(resolve, 5));
  });
  return new Set(cardRenders);
};

async function show(statuses: Status[], ids = statuses.map((s) => s.id as number), queue: object[] = []) {
  server.use(
    http.get('/api/v1/printers/', () => HttpResponse.json(ids.map(printer))),
    // Only the socket brings a status here.
    http.get('/api/v1/bulk/printer-statuses', () => new Promise<never>(() => {})),
    http.get('/api/v1/printers/:id/status', () => new Promise<never>(() => {})),
    http.get('/api/v1/queue/', () => HttpResponse.json(queue)),
  );
  const { rerender } = render(null, { wrapper: Providers });
  await waitFor(() => expect(receive).toBeDefined());
  // As on opening the page in a running app: the socket has already filled in
  // every printer's status. (A card the filter hides asks for nothing itself.)
  client.setQueryData(['printers'], ids.map(printer));
  for (const s of statuses) receive!({ type: 'printer_status', printer_id: s.id, data: s });
  rerender(<PrintersPage />);
  // Let the other reads land, so nothing but the message under test redraws.
  let seen = -1;
  while (seen !== cardRenders.length) {
    seen = cardRenders.length;
    await act(async () => {
      await Promise.race([batchesSettled(), new Promise((resolve) => setTimeout(resolve, 200))]);
      await new Promise((resolve) => setTimeout(resolve, 100));
    });
  }
}

beforeEach(() => {
  receive = undefined;
  store = new Map([['printerCardSize', '1']]);
  vi.mocked(localStorage.getItem).mockImplementation((key: string) => store.get(key) ?? null);
  vi.mocked(localStorage.setItem).mockImplementation((key: string, value: string) => void store.set(key, String(value)));
  client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity, staleTime: Infinity } } });
  Object.defineProperty(document, 'hidden', { configurable: true, value: true });
  vi.stubGlobal(
    'WebSocket',
    class {
      static OPEN = 1;
      readyState = 1;
      onmessage: ((event: MessageEvent) => void) | null = null;
      constructor() {
        receive = (message) => this.onmessage?.(new MessageEvent('message', { data: JSON.stringify(message) }));
      }
      send() {}
      close() {}
    },
  );
});

afterEach(() => {
  vi.useRealTimers();
  setColorCatalog({});
  Object.defineProperty(document, 'hidden', { configurable: true, value: false });
  vi.mocked(localStorage.getItem).mockReset();
  vi.mocked(localStorage.setItem).mockReset();
});

describe('PrintersPage: a routine status message redraws one card', () => {
  it('of 81, for a temperature, progress, remaining time or Wi-Fi change', { timeout: 60000 }, async () => {
    store.set('printerCardSize', '2');
    await show(Array.from({ length: 81 }, (_, i) => running(i + 1)));
    expect(cardOrder()).toHaveLength(81);

    const amsBefore = client.getQueryData<Status>(['printerStatus', 7])!.ams;
    expect([...await send(7, running(7, { temperatures: { nozzle: 251, bed: 70 } }))]).toEqual([7]);
    // The write keeps the untouched AMS object, so what is memoised on it holds.
    expect(client.getQueryData<Status>(['printerStatus', 7])!.ams).toBe(amsBefore);
    expect(client.getQueryData(['printerStatus', 7])).toMatchObject({ temperatures: { nozzle: 251 } });

    expect([...await send(8, { progress: 11 })]).toEqual([8]);
    expect([...await send(9, { remaining_time: 5 })]).toEqual([9]);
    expect([...await send(10, { wifi_signal: -61 })]).toEqual([10]);
  });

  it('and so does a fault that is not counted', async () => {
    store.set('printerSortBy', 'status');
    await show([1, 2, 3].map((id) => running(id)));
    expect([...await send(2, { hms_errors: [unknownFault] })]).toEqual([2]);
  });

  it('without matching the queue to its filament again, until the filament changes', async () => {
    store.set('printerCardSize', '2');
    const job = {
      id: 1, printer_id: null, archive_id: 1, position: 1, status: 'pending', archive_name: 'White part',
      print_time_seconds: 60, scheduled_time: null, required_filament_types: ['PETG'],
      filament_overrides: [{ slot_id: 1, type: 'PETG', color: '#FFFFFF', tray_info_idx: 'GFG99', force_color_match: true }],
    };
    await show([running(1)], [1], [job]);
    expect(screen.getByText('White part')).toBeInTheDocument();
    const matches = vi.mocked(filterCompatibleQueueItems);

    matches.mockClear();
    await send(1, running(1, { temperatures: { nozzle: 251, bed: 70 } }));
    expect(matches).not.toHaveBeenCalled();

    await send(1, running(1, { ams: [{ id: 0, humidity: 3, temp: 25, tray: [{ id: 0, tray_type: 'PETG', tray_color: 'C12E1FFF', tray_info_idx: 'GFG99' }] }] }));
    expect(matches).toHaveBeenCalled();
    expect(screen.queryByText('White part')).not.toBeInTheDocument();
  });

  it('nor for an external spool only job, until that spool changes (#4128)', async () => {
    store.set('printerCardSize', '2');
    const job = {
      id: 1, printer_id: null, archive_id: 1, position: 1, status: 'pending', archive_name: 'Soft part',
      print_time_seconds: 60, scheduled_time: null, required_filament_types: ['TPU'], filament_overrides: null,
      external_spool_only: true,
    };
    const tpu = { id: 0, tray_type: 'TPU', tray_color: 'FFFFFFFF', tray_info_idx: 'GFU99' };
    const inAms = [{ id: 0, humidity: 3, temp: 25, tray: [tpu] }];
    const outside = [{ ...tpu, id: 254 }];
    await show([running(1, { ams: inAms })], [1], [job]);
    const matches = vi.mocked(filterCompatibleQueueItems);
    // TPU in the AMS is no use to it.
    expect(screen.queryByText('Soft part')).not.toBeInTheDocument();

    await send(1, running(1, { ams: inAms, vt_tray: outside }));
    expect(screen.getByText('Soft part')).toBeInTheDocument();

    matches.mockClear();
    await send(1, running(1, { ams: inAms, vt_tray: outside, temperatures: { nozzle: 251, bed: 70 }, progress: 11, wifi_signal: -61 }));
    expect(matches).not.toHaveBeenCalled();
    expect(screen.getByText('Soft part')).toBeInTheDocument();

    await send(1, running(1, { ams: inAms, vt_tray: [{ ...outside[0], tray_type: 'PETG' }] }));
    // The card's count and the widget each match once more.
    expect(matches).toHaveBeenCalledTimes(2);
    expect(screen.queryByText('Soft part')).not.toBeInTheDocument();
  });
});

describe('PrintersPage: what the views read still updates them at once', () => {
  it('filters by print state, connection, and counted faults', async () => {
    store.set('printerStatusFilter', 'printing');
    await show([1, 2, 3].map((id) => running(id)));
    expect(cardOrder()).toEqual([1, 2, 3]);

    await send(1, { state: 'PAUSE' });
    expect(cardOrder()).toEqual([2, 3]);
    await send(2, { connected: false });
    expect(cardOrder()).toEqual([3]);
    await send(1, { state: 'RUNNING' });
    expect(cardOrder()).toEqual([1, 3]);
  });

  it('filters by a fault appearing and clearing', async () => {
    store.set('printerStatusFilter', 'error');
    await show([1, 2].map((id) => running(id)));
    expect(cardOrder()).toEqual([]);

    await send(2, { hms_errors: [unknownFault] });
    expect(cardOrder()).toEqual([]);
    await send(2, { hms_errors: [knownFault] });
    expect(cardOrder()).toEqual([2]);
    await send(2, { hms_errors: [] });
    expect(cardOrder()).toEqual([]);
  });

  it('takes in a printer whose first status arrives', async () => {
    store.set('printerStatusFilter', 'printing');
    await show([running(1)], [1, 2]);
    expect(cardOrder()).toEqual([1]);

    await send(2, running(2));
    expect(cardOrder()).toEqual([1, 2]);
  });

  it('groups by status', async () => {
    store.set('printerSortBy', 'status');
    await show([1, 2, 3].map((id) => running(id)));
    const groups = () => screen.getAllByRole('heading', { level: 2 }).map((h) => h.textContent);
    expect(groups()).toEqual(['Printing(3)']);

    await send(1, { state: 'PAUSE' });
    expect(groups()).toEqual(['Printing(2)', 'Paused(1)']);
    await send(2, { hms_errors: [knownFault] });
    expect(groups()).toEqual([expect.stringMatching(/\(1\)$/), 'Printing(1)', 'Paused(1)']);
    await send(3, { connected: false });
    expect(groups()).toHaveLength(3);
    expect(groups()).toContain('Offline(1)');
  });

  it.each(['all', 'printing'])('sorts by remaining time with the status filter on "%s"', async (filter) => {
    store.set('printerSortBy', 'eta');
    store.set('printerStatusFilter', filter);
    await show([1, 2, 3].map((id) => running(id)));
    expect(cardOrder()).toEqual([1, 2, 3]);

    await send(3, { remaining_time: 1 });
    expect(cardOrder()).toEqual([3, 1, 2]);
  });

  it('sorts by remaining time with no filter when a printer goes offline', async () => {
    store.set('printerSortBy', 'eta');
    await show([1, 2, 3].map((id) => running(id)));
    await send(1, { connected: false });
    expect(cardOrder()).toEqual([2, 3, 1]);
  });

  it('sorts the cam wall by status with no filter', async () => {
    store.set('printerSortBy', 'status');
    store.set('printerPageView', 'camwall');
    await show([1, 2, 3].map((id) => running(id)));
    const wall = () => screen.getByTestId('camwall-grid').textContent!.match(/Printer \d\d/g)!.filter((n, i, all) => all.indexOf(n) === i);
    expect(wall()).toEqual(['Printer 01', 'Printer 02', 'Printer 03']);

    await send(3, { hms_errors: [knownFault] });
    expect(wall()).toEqual(['Printer 03', 'Printer 01', 'Printer 02']);
    await send(1, { connected: false });
    expect(wall()).toEqual(['Printer 03', 'Printer 02', 'Printer 01']);
  });

  it('uses the latest status when the sort, filter or grouping is switched', async () => {
    const user = userEvent.setup();
    await show([1, 2, 3].map((id) => running(id)));
    // Not something the name order reads, so the page had no reason to render.
    await send(3, { remaining_time: 1 });
    await send(2, { remaining_time: 2 });

    const pick = async (current: RegExp, option: RegExp) => {
      await user.click((await screen.findAllByRole('button', { name: current }))[0]);
      const options = await screen.findAllByRole('button', { name: option });
      await user.click(options[options.length - 1]);
    };
    await pick(/^Name$/, /^ETA$/);
    expect(cardOrder()).toEqual([3, 2, 1]);
    // Now it is what the order reads, from the first message on.
    await send(1, { remaining_time: 0.5 });
    expect(cardOrder()).toEqual([1, 3, 2]);

    await send(1, { state: 'PAUSE' });
    await pick(/^All Status/i, /^Paused$/);
    expect(cardOrder()).toEqual([1]);
  });

  it('takes back a printer whose unused status was dropped from the cache, for the same status', async () => {
    store.set('printerStatusFilter', 'printing');
    const idle = running(2, { state: 'IDLE' });
    await show([running(1), idle]);
    expect(cardOrder()).toEqual([1]);

    // React Query drops a query nobody watches, as with a card the filter hides.
    const unused = client.getQueryCache().find({ queryKey: ['printerStatus', 2] })!;
    expect(unused.getObserversCount()).toBe(0);
    await act(async () => client.getQueryCache().remove(unused));

    const user = userEvent.setup();
    await user.click((await screen.findAllByRole('button', { name: /^Printing$/ }))[0]);
    const options = await screen.findAllByRole('button', { name: /^Idle$/ });
    await user.click(options[options.length - 1]);
    expect(cardOrder()).toEqual([]);

    // The only message: no other printer's can put the page right.
    await send(2, idle);
    expect(cardOrder()).toEqual([2]);
  });

  it('keeps the bulk toolbar in step with the plate-clear gate', async () => {
    await show([1, 2].map((id) => running(id, { state: 'FINISH' })));
    const user = userEvent.setup();
    await user.click(screen.getAllByTitle('Select')[0]);
    const toolbar = () => screen.getByText(/selected/i).closest('div')!;
    await user.click(within(toolbar()).getByRole('button', { name: 'Select All' }));
    const clearPlate = () => within(toolbar()).getByRole('button', { name: 'Clear Bed' });
    expect(clearPlate()).toBeDisabled();

    await send(1, { awaiting_plate_clear: true });
    expect(clearPlate()).toBeEnabled();
    await send(1, { awaiting_plate_clear: false });
    expect(clearPlate()).toBeDisabled();
  });
});

/** Minutes pass with no message: only timers set from here on run, so not React Query's polling. */
const holdClock = () => vi.useFakeTimers({ toFake: ['Date', 'setInterval', 'clearInterval'] });
const pass = async (minutes: number) => {
  cardRenders.length = 0;
  await act(async () => {
    vi.advanceTimersByTime(minutes * 60_000);
    await new Promise((resolve) => setTimeout(resolve, 5));
  });
  return new Set(cardRenders);
};

describe('PrintersPage: text that follows the clock moves on without a message', () => {
  const card = (id: number) => document.getElementById(`printer-card-${id}`)!;
  const job = (id: number, over: Status = {}) => running(id, { current_print: 'part.gcode', ...over });

  it.each(['1', '2'])('the completion time of a paused print, on that card alone (card size %s)', async (size) => {
    store.set('printerCardSize', size);
    await show([1, 2, 3, 4, 5].map((id) => job(id)));
    holdClock();
    const eta = () => `ETA ${formatETA(101)}`;

    // Printing cards get messages all the time and need no clock of their own.
    expect([...await pass(3)]).toEqual([]);

    await send(1, { state: 'PAUSE' });
    await send(3, { state: 'PAUSE', remaining_time: 0 });
    await send(4, { state: 'PAUSE', connected: false });
    await send(5, { state: 'IDLE' });
    const before = eta();
    expect(card(1)).toHaveTextContent(before);

    expect([...await pass(3)]).toEqual([1]);
    expect(eta()).not.toBe(before);
    expect(card(1)).toHaveTextContent(eta());

    // Resumed: the clock stops, and starts again with the next pause.
    await send(1, { state: 'RUNNING' });
    expect([...await pass(3)]).toEqual([]);
    await send(1, { state: 'PAUSE' });
    expect([...await pass(3)]).toEqual([1]);
    expect(card(1)).toHaveTextContent(eta());
  });

  it('but not a paused card that has no completion time to show', async () => {
    store.set('printerCardSize', '2');
    await show([1, 2].map((id) => job(id)));
    holdClock();
    // Without a job name a full card shows no print, so no completion time.
    await send(1, { state: 'PAUSE', current_print: null });
    expect(card(1)).not.toHaveTextContent('ETA');
    expect([...await pass(3)]).toEqual([]);

    client.setQueryData(['printers'], [{ ...printer(1), is_active: false }, printer(2)]);
    await send(1, { state: 'PAUSE', current_print: 'part.gcode' });
    expect(card(1)).not.toHaveTextContent('ETA');
    expect([...await pass(3)]).toEqual([]);
  });

  it("the next job's planned time, without its card or matching the queue again", async () => {
    store.set('printerCardSize', '2');
    await show([1, 2].map((id) => running(id, { state: 'IDLE' })));
    holdClock();
    await act(async () => {
      client.setQueryData(['queue', 1, 'pending', 'A1'], [{
        id: 1, printer_id: 1, archive_id: 1, position: 1, status: 'pending', archive_name: 'Planned part', print_time_seconds: 60,
        scheduled_time: new Date(Date.now() + 30.5 * 60_000).toISOString(), required_filament_types: ['PETG'],
      }]);
      await new Promise((resolve) => setTimeout(resolve, 5));
    });
    expect(card(1)).toHaveTextContent('in 30m');

    vi.mocked(filterCompatibleQueueItems).mockClear();
    expect([...await pass(20)]).toEqual([]);
    expect(card(1)).toHaveTextContent('in 10m');
    expect(filterCompatibleQueueItems).not.toHaveBeenCalled();
  });
});

describe('PrintersPage: the colour catalog', () => {
  it('loading after the cards names the slots, with one render per card', async () => {
    store.set('printerCardSize', '2');
    await show([1, 2].map((id) => running(id)));
    await userEvent.setup().hover(within(document.getElementById('printer-card-1')!).getAllByText('PETG')[0]);
    expect(await screen.findByText('White')).toBeInTheDocument();

    cardRenders.length = 0;
    await act(async () => setColorCatalog({ ffffff: 'Jade White' }));
    expect(screen.getByText('Jade White')).toBeInTheDocument();
    expect([...cardRenders].sort()).toEqual([1, 2]);
  });
});
