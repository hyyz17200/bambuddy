/**
 * Sorted by remaining time or status, the Printers page follows the status
 * messages with no filter set too.
 *
 * The order was memoised on the filtered list alone, and with no filter that is
 * the printers array itself, which a status message leaves as it was. So the
 * cards kept the order of the last page load or filter change.
 *
 * The messages go through the real useWebSocket, as a hidden tab gets them:
 * written straight to the cache (#2754).
 */
import type { ReactNode } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter } from 'react-router-dom';
import { http, HttpResponse } from 'msw';
import { server } from '../mocks/server';
import { AuthProvider } from '../../contexts/AuthContext';
import { EmbeddedCameraProvider } from '../../contexts/EmbeddedCameraContext';
import { ThemeProvider } from '../../contexts/ThemeContext';
import { ToastProvider } from '../../contexts/ToastContext';
import { useWebSocket } from '../../hooks/useWebSocket';
import { PrintersPage } from '../../pages/PrintersPage';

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

const knownFault = { attr: 0x0700, code: '0x8011', severity: 2, description: 'AMS filament ran out.' };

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

/** A status message for one printer, as the server sends it. */
const send = async (id: number, data: Status) => {
  await act(async () => {
    receive!({ type: 'printer_status', printer_id: id, data });
    // React Query tells its observers on a zero timer.
    await new Promise((resolve) => setTimeout(resolve, 5));
  });
};

async function show(statuses: Status[], ids = statuses.map((s) => s.id as number)) {
  server.use(
    http.get('/api/v1/printers/', () => HttpResponse.json(ids.map(printer))),
    // Only the socket brings a status here.
    http.get('/api/v1/bulk/printer-statuses', () => new Promise<never>(() => {})),
    http.get('/api/v1/printers/:id/status', () => new Promise<never>(() => {})),
    http.get('/api/v1/queue/', () => HttpResponse.json([])),
  );
  const { rerender } = render(null, { wrapper: Providers });
  await waitFor(() => expect(receive).toBeDefined());
  // As on opening the page in a running app: the socket has already filled in
  // every printer's status. (A card the filter hides asks for nothing itself.)
  client.setQueryData(['printers'], ids.map(printer));
  for (const s of statuses) receive!({ type: 'printer_status', printer_id: s.id, data: s });
  rerender(<PrintersPage />);
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 100));
  });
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
  Object.defineProperty(document, 'hidden', { configurable: true, value: false });
  vi.mocked(localStorage.getItem).mockReset();
  vi.mocked(localStorage.setItem).mockReset();
});

describe('PrintersPage: the order follows the status messages', () => {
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
});
